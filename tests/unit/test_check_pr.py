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
    # Removed in this PR -> not reported as missing even without a removal verb.
    assert check_pr(repo, "base", "Fixes `connect`").warnings == ()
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
    "text",
    [
        "Adds unit tests and updates the docs.",
        "Updated the README. Added regression tests.",
        "Tests added. Docs updated.",
        "Added two unit tests. Documentation updated.",
        "Unit tests were added. Docs have been updated.",
    ],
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
        "Tests were not added. Docs were not updated.",
        "Run tests locally. See the documentation.",
        "Adds a test runner.",
        "- [ ] Add tests\n- [ ] Update documentation",
        "- [ ] Fix `missing_config`.\n- [ ] Update `save_config`.",
        "<!-- Add tests -->\n\n```sh\nupdate docs\n```",
        "See `foo` and [`external_api`](https://example.org).",
        "Fixes `load_config` without changing `missing_config`.",
        "`missing_config` was removed earlier.",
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


def test_subdirectory_path_resolves_to_repo_root(repo: Path) -> None:
    assert check_pr(repo / "src", "base", "Fixes `load_config`.").warnings == ()


def test_file_becoming_symlink_does_not_fail(repo: Path) -> None:
    sha = subprocess.check_output(
        ["git", "-C", str(repo), "hash-object", "-w", "--stdin"],
        input="src/config.py",
        text=True,
    ).strip()
    _git(repo, "update-index", "--cacheinfo", f"120000,{sha},client.py")
    _git(repo, "commit", "-qm", "change file type")
    assert (
        subprocess.check_output(
            ["git", "-C", str(repo), "diff", "--name-status", "HEAD^", "HEAD"], text=True
        ).strip()
        == "T\tclient.py"
    )
    report = check_pr(repo, "HEAD^", "Removed `connect`.")
    assert report.warnings == ()


def test_rust_inline_tests_count_as_tests(repo: Path) -> None:
    rs = repo / "src/lib.rs"
    base_src = (
        "pub fn add(a: i32, b: i32) -> i32 { a + b }\n\n"
        "#[cfg(test)]\nmod tests {\n    use super::*;\n"
        "    #[test]\n    fn it_adds() { assert_eq!(add(1, 2), 3); }\n}\n"
    )
    rs.write_text(base_src)
    _commit(repo)
    # Editing production code above #[cfg(test)] should still flag "Adds tests."
    rs.write_text(base_src.replace("a + b", "a + b + 0"))
    _commit(repo)
    assert [(w.kind, w.subject) for w in check_pr(repo, "HEAD^", "Adds tests.").warnings] == [
        ("no_tests", "tests")
    ]
    # Editing inside #[cfg(test)] mod tests should satisfy "Adds tests."
    rs.write_text(
        base_src.replace("a + b", "a + b + 0").replace(
            "assert_eq!(add(1, 2), 3);",
            "assert_eq!(add(1, 2), 3);\n        assert_eq!(add(0, 0), 0);",
        )
    )
    _commit(repo)
    assert check_pr(repo, "HEAD^", "Adds tests.").warnings == ()


def test_word_in_other_file_is_not_missing_and_changed_line_is_not_untouched(repo: Path) -> None:
    (repo / "notes.txt").write_text("Mentions rare_token in plain text.\n")
    _commit(repo)
    warnings = check_pr(repo, "HEAD^", "Fixes `rare_token` and `truly_absent_xyz`.").warnings
    assert [(w.kind, w.subject) for w in warnings] == [("missing", "truly_absent_xyz")]
    (repo / "src/config.py").write_text(
        "def load_config():\n    return 20\n\ndef save_config():\n    return 2\n"
    )
    _commit(repo)
    # rare_token is plain text (not a function, class or file) -> neither missing nor untouched.
    assert check_pr(repo, "HEAD^", "Fixes `rare_token`.").warnings == ()
    # Dotted name whose last part exists at HEAD -> not missing.
    assert check_pr(repo, "HEAD^", "Fixes `missing_mod.load_config`.").warnings == ()


def test_python_builtins_do_not_suppress_non_python_or_mixed_repo_symbols(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q")
    (tmp_path / "src").mkdir()
    (tmp_path / "scripts").mkdir()
    (tmp_path / "src/format.js").write_text(
        "function format(value) {\n  return String(value);\n}\n"
    )
    (tmp_path / "src/app.js").write_text("function main() {\n  return 1;\n}\n")
    (tmp_path / "scripts/helper.py").write_text("def helper():\n    return 1\n")
    _commit(tmp_path)
    _git(tmp_path, "tag", "base")

    # PR touches only JS (even though repo contains scripts/helper.py).
    (tmp_path / "src/app.js").write_text("function main() {\n  return 2;\n}\n")
    _commit(tmp_path)
    assert [
        (w.kind, w.subject) for w in check_pr(tmp_path, "base", "Updates `format`.").warnings
    ] == [("untouched", "format")]

    # PR touches both Python and JS, leaving JS `format` untouched -> still warns.
    (tmp_path / "scripts/helper.py").write_text("def helper():\n    return 2\n")
    _commit(tmp_path)
    assert [
        (w.kind, w.subject) for w in check_pr(tmp_path, "base", "Updates `format`.").warnings
    ] == [("untouched", "format")]


@pytest.mark.parametrize(
    "text",
    [
        "While writing tests from the documentation, I found pages that miss exceptions.",
        "When updating the docs, I noticed a typo.",
        "After adding tests, CI still timed out.",
        "Before changing the docs, check the API.",
    ],
)
def test_subordinate_gerund_clauses_do_not_trigger_claim_warnings(repo: Path, text: str) -> None:
    assert check_pr(repo, "base", text).warnings == ()


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Fixes the bug and adds unit tests.", {"no_tests"}),
        ("We are updating the docs.", {"no_docs"}),
        ("Adds unit tests and updates the docs.", {"no_tests", "no_docs"}),
        ("Tests added. Docs updated.", {"no_tests", "no_docs"}),
        ("Unit tests were added. Docs have been updated.", {"no_tests", "no_docs"}),
    ],
)
def test_direct_coordinated_and_passive_claims_still_warn(
    repo: Path, text: str, expected: set[str]
) -> None:
    assert {w.kind for w in check_pr(repo, "base", text).warnings} == expected


def test_extensionless_filenames_and_ambiguous_basenames(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q")
    (tmp_path / "Makefile").write_text("all:\n\techo 1\n")
    (tmp_path / "app.py").write_text("def run():\n    return 1\n")
    _commit(tmp_path)
    _git(tmp_path, "tag", "base")

    # Unmodified single Makefile -> untouched, not missing.
    (tmp_path / "app.py").write_text("def run():\n    return 2\n")
    _commit(tmp_path)
    assert [
        (w.kind, w.subject) for w in check_pr(tmp_path, "base", "Updated the `Makefile`.").warnings
    ] == [("untouched", "Makefile")]

    # Modified single Makefile -> no warning.
    (tmp_path / "Makefile").write_text("all:\n\techo 2\n")
    _commit(tmp_path)
    assert check_pr(tmp_path, "base", "Updated the `Makefile`.").warnings == ()

    # Ambiguous basenames: only one of two Makefiles changed can support the claim.
    (tmp_path / "examples").mkdir()
    (tmp_path / "examples/Makefile").write_text("all:\n\techo a\n")
    _commit(tmp_path)
    _git(tmp_path, "tag", "ambig")
    (tmp_path / "examples/Makefile").write_text("all:\n\techo b\n")
    _commit(tmp_path)
    assert check_pr(tmp_path, "ambig", "Updated the `Makefile`.").warnings == ()

    # Ambiguous basenames: both Makefiles changed -> no warning.
    (tmp_path / "Makefile").write_text("all:\n\techo 3\n")
    _commit(tmp_path)
    assert check_pr(tmp_path, "ambig", "Updated the `Makefile`.").warnings == ()


def test_planted_warning_matching_survives_baseline_collision() -> None:
    from tests.eval.check_pr_eval import match_planted_warning, new_warnings_delta

    baseline = (PRWarning("no_tests", "tests", "While writing tests, I found doc bugs."),)
    mutated = (
        *baseline,
        PRWarning("no_tests", "tests", "Added two unit tests."),
    )
    assert (
        match_planted_warning(baseline, mutated, "no_tests", "tests", "Added two unit tests.")
        is True
    )
    assert (
        match_planted_warning(baseline, baseline, "no_tests", "tests", "Added two unit tests.")
        is False
    )
    assert new_warnings_delta(baseline, mutated) == [("no_tests", "tests", "Added two unit tests.")]

    assert not match_planted_warning(baseline, mutated, "no_tests", "tests", "Updates tests.")


def test_direct_claim_and_clause_boundaries(repo: Path) -> None:
    text = (
        "Fixes the delay reported by `telemetry_agent`. "
        "Fixes the crash in `missing_crash_fn`. "
        "Fixes `load_config`, using `missing_helper` instead. "
        "Without changing docs, this PR adds tests."
    )
    assert [(w.kind, w.subject) for w in check_pr(repo, "base", text).warnings] == [
        ("missing", "missing_crash_fn"),
        ("no_tests", "tests"),
    ]


def test_inline_and_unmatched_html_tags_do_not_hide_description(repo: Path) -> None:
    inline = "Mentions `<details>` in prose.\n\nFixes `missing_after_inline`."
    assert [(w.kind, w.subject) for w in check_pr(repo, "base", inline).warnings] == [
        ("missing", "missing_after_inline")
    ]
    unmatched = "Removed bare <details> tag.\n\nFixes `missing_after_unmatched`."
    assert [(w.kind, w.subject) for w in check_pr(repo, "base", unmatched).warnings] == [
        ("missing", "missing_after_unmatched")
    ]
    fenced = "```html\n<details>\n```\n\nFixes `missing_after_fence`."
    assert [(w.kind, w.subject) for w in check_pr(repo, "base", fenced).warnings] == [
        ("missing", "missing_after_fence")
    ]


@pytest.mark.parametrize(
    "text",
    [
        "> Adds unit tests.\n> Updates docs.",
        "- [ ] Add unit tests\n  covering all edge cases and error paths.",
        "Tests added? No",
        "Docs updated? N/A",
        "Tests added: none",
        "Updates test dependencies.",
        "Updates test requirements.",
    ],
)
def test_ignores_quotes_wrapped_unticked_answers_and_test_deps(repo: Path, text: str) -> None:
    assert check_pr(repo, "base", text).warnings == ()


@pytest.mark.parametrize(
    "test_file",
    ["tests.py", "FooTests.cs", "features/login.feature"],
)
def test_recognises_additional_test_paths(repo: Path, test_file: str) -> None:
    path = repo / test_file
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("test\n")
    _commit(repo)
    assert check_pr(repo, "HEAD^", "Adds unit tests.").warnings == ()


@pytest.mark.parametrize("doc_file", ["README", "docs/diagram.png", "docs/guide.txt"])
def test_recognises_plain_readme_and_docs_dir(repo: Path, doc_file: str) -> None:
    path = repo / doc_file
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("doc\n")
    _commit(repo)
    assert check_pr(repo, "HEAD^", "Updates the docs.").warnings == ()


def test_nested_path_and_deleted_extensionless_file(repo: Path) -> None:
    (repo / "Loader").write_text("load")
    _commit(repo)
    (repo / "Loader").unlink()
    (repo / "src/config.py").write_text("LIMIT = 1")
    _commit(repo)
    report = check_pr(repo, "HEAD^", "Updates `Loader`. Edits src/config.py.")
    assert report.unmentioned_files == ()
    # Loader was deleted in this PR -> not reported as missing under the narrower rule.
    assert report.warnings == ()


def test_non_python_constant_owns_stdlib_name(repo: Path) -> None:
    (repo / "client.js").write_text("export const calendar = 12;")
    _commit(repo)
    (repo / "client.py").write_text("BUILD = 3")
    _commit(repo)
    # Constants are not functions, classes or files -> no untouched warning.
    assert check_pr(repo, "HEAD^", "Updates `calendar`.").warnings == ()


def test_standalone_rust_test_body(repo: Path) -> None:
    source = repo / "src/payment.rs"
    code = '#[test]\nfn rounds() {\n    assert_eq!(3, 3);\n}\nfn payment() { println!("}"); }'
    source.write_text(code)
    _commit(repo)
    source.write_text(code.replace("3, 3", "4, 4"))
    _commit(repo)
    assert not check_pr(repo, "HEAD^", "Updates tests.").warnings
    source.write_text(source.read_text().replace("payment()", "amount()"))
    _commit(repo)
    assert check_pr(repo, "HEAD^", "Updates tests.").warnings[0].kind == "no_tests"


def test_follow_on_names_and_test_suffix(repo: Path) -> None:
    # Only check subsequent names in a list or directly after "to"/"with".
    assert (
        check_pr(repo, "base", "Update `load_config` to use the `missing_b` method.").warnings == ()
    )
    assert [
        (w.kind, w.subject)
        for w in check_pr(repo, "base", "Updates `load_config` to `missing_b`.").warnings
    ] == [("missing", "missing_b")]
    assert [
        (w.kind, w.subject)
        for w in check_pr(repo, "base", "Updates `load_config` with `missing_b`.").warnings
    ] == [("missing", "missing_b")]
    assert [
        (w.kind, w.subject)
        for w in check_pr(
            repo, "base", "Updates `load_config`, `missing_b` and `missing_c`."
        ).warnings
    ] == [("missing", "missing_b"), ("missing", "missing_c")]
    # Skip names directly followed by "test" or "tests".
    assert check_pr(repo, "base", "Fixes `missing_foo` test.").warnings == ()
    assert check_pr(repo, "base", "Fixes `missing_foo` tests.").warnings == ()


@pytest.mark.parametrize(
    "text",
    [
        "Happy to add tests.",
        "I can add tests.",
        "TODO: add tests.",
        "I didn\u2019t add tests.",
        "We didn\u2019t update the docs.",
    ],
)
def test_ignores_willingness_todo_and_curly_apostrophe_negation(repo: Path, text: str) -> None:
    assert check_pr(repo, "base", text).warnings == ()


def test_moved_file_without_edits_and_added_script_stem(repo: Path) -> None:
    _git(repo, "mv", "client.py", "network.py")
    (repo / "tools").mkdir()
    (repo / "tools/bench.py").write_text("print('bench')\n")
    _commit(repo)
    assert check_pr(repo, "HEAD^", "Moves `connect`.").warnings == ()
    assert check_pr(repo, "HEAD^", "Adds the `bench` script.").warnings == ()


def test_many_backticks_are_fast_and_inline_code_stops_at_blank_line(repo: Path) -> None:
    import time

    from glowfin.drift.check_pr import _strip_hidden_markup

    t0 = time.perf_counter()
    assert _strip_hidden_markup("`" * 320 + " Fixes `missing_fn`.")
    assert time.perf_counter() - t0 < 0.5
    text = "Start `unclosed\n\n<!-- Adds tests. -->\n\nFixes `missing_after_blank`."
    assert [(w.kind, w.subject) for w in check_pr(repo, "base", text).warnings] == [
        ("missing", "missing_after_blank")
    ]


def test_crlf_hidden_comment_after_code_block_is_ignored(repo: Path) -> None:
    text = "```sh\r\necho ok\r\n```\r\n<!-- Adds tests. -->\r\n"
    assert check_pr(repo, "base", text).warnings == ()


def test_full_filename_with_extension_is_recognised(repo: Path) -> None:
    (repo / "go.sum").write_text("example v1.0.0 h1:abc\n")
    (repo / "requirements.txt").write_text("pytest==8.0.0\n")
    _commit(repo)
    assert check_pr(repo, "HEAD^", "Updates `go.sum` and `requirements.txt`.").warnings == ()
    assert [
        (w.kind, w.subject) for w in check_pr(repo, "HEAD^", "Updates `missing.sum`.").warnings
    ] == [("missing", "missing.sum")]
    (repo / "go.sum").unlink()
    _commit(repo)
    assert check_pr(repo, "HEAD^", "Updates `go.sum`.").warnings == ()
