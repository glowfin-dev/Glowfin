"""Unit tests for question routing."""

from __future__ import annotations

import pytest

from glowfin.retrieval.router import identifiers_in, literals_in, plan_query


def test_identifiers_in_questions() -> None:
    assert identifiers_in("what does select_context do") == ["select_context"]
    assert identifiers_in("How does CaseInsensitiveDict keep keys?") == ["CaseInsensitiveDict"]
    assert identifiers_in("What does NonError.wrap do?") == ["NonError.wrap"]
    assert identifiers_in("why does `run` fail and what does load() return") == ["run", "load"]
    assert identifiers_in("How are redirects followed? It works.") == []


@pytest.mark.parametrize(
    ("question", "literals"),
    [
        ("Where is the HTTP handler for the /federate endpoint?", ["/federate"]),
        ("what does the /-/reload endpoint do", ["/-/reload"]),
        (
            "Where do /api/v1/query and /api/v1/query_range go?",
            ["/api/v1/query", "/api/v1/query_range"],
        ),
        ('Where does "context deadline exceeded" come from?', ["context deadline exceeded"]),
        (
            "What does --web.enable-lifecycle do?",
            ["--web.enable-lifecycle", '"web.enable-lifecycle"'],
        ),
        ("How is `.rgignore` read?", [".rgignore"]),
        # Plain names and words are left to the symbol and keyword searches.
        ("How does `select_context` pick chunks?", []),
        ("What does 'federate' mean?", []),
        ("Is input/output handled, and TCP/IP? What is 1/2?", []),
        ("It's what the user's config says", []),
    ],
)
def test_exact_text_a_question_quotes(question: str, literals: list[str]) -> None:
    assert literals_in(question) == literals
    assert plan_query(question).literals == tuple(literals)


@pytest.mark.parametrize(
    ("question", "kind"),
    [
        ("how is this project structured?", "overview"),
        ("where should I start reading the code", "overview"),
        ("how do I run the tests before opening a pull request", "setup"),
        ("which environment variable sets the data directory", "setup"),
        ("what does is_loopback check", "lookup"),
        ("how are citations validated", "code"),
        ("what are the main entry points of this project?", "overview"),
        ("how do I install the development dependencies", "setup"),
        ("which python versions are supported", "setup"),
        # Setup words that name parts of the code, and design questions about them.
        ("what is the dependency chain from the config loader to the app factory", "code"),
        ("how would you refactor the configuration option formatter", "code"),
        ("why is the assertion rewrite hook installation verified in a subprocess", "code"),
        ("how is a command loaded from an entry point found", "code"),
        ("what does the overall architecture of the plugin manager look like", "code"),
    ],
)
def test_question_kinds(question: str, kind: str) -> None:
    assert plan_query(question).kind == kind


def test_docs_count_less_for_code_questions() -> None:
    code, setup = plan_query("how are citations validated"), plan_query("how do I install it")
    assert code.category_weight("docs") < code.category_weight("code")
    assert setup.category_weight("docs") == setup.category_weight("config") == 1.0


@pytest.mark.parametrize(
    ("path", "is_test"),
    [
        ("tests/test_api.py", True),
        ("src/pkg/api_test.go", True),
        ("test/retry.ts", True),
        ("source/core/Ky.spec.ts", True),
        ("test-shrinker/src/main/java/com/example/Main.java", True),
        ("crates/uv-test/src/lib.rs", True),
        ("pkg/util/testing/wrappers.go", True),
        ("integration-tests/run.sh", True),
        ("src/testing_utils.py", False),
        ("t/lib/Foo.pm", True),  # Perl keeps its tests in `t/` and `xt/`
        ("xt/bar.pl", True),
        ("lib/Foo.pm", False),
        ("src/t/tool.py", False),
        ("src/requests/models.py", False),
        ("src/contest/rules.py", False),
        ("pkg/latest/api.go", False),
    ],
)
def test_test_paths(path: str, is_test: bool) -> None:
    from glowfin.retrieval.router import is_test_path

    assert is_test_path(path) is is_test


def test_tests_count_less_unless_the_question_is_about_tests() -> None:
    from glowfin.ingestion.chunker import IndexChunk

    def chunk(path: str) -> IndexChunk:
        return IndexChunk(path, "f", "function", "", "", "", 1, 2, "python", 3)

    behaviour = plan_query("how are retries scheduled")
    assert behaviour.weight(chunk("tests/test_retry.py")) < behaviour.weight(chunk("src/retry.py"))
    about_tests = plan_query("how do the retry tests fake the clock")
    assert about_tests.weight(chunk("tests/test_retry.py")) == 1.0


def test_inline_test_modules() -> None:
    from glowfin.retrieval.router import in_test_module

    assert in_test_module("tests.panic_in_parallel")
    assert in_test_module("walk.test.helper")
    assert not in_test_module("tests")  # the module itself is not code to tour
    assert not in_test_module("WalkBuilder.build_parallel")
    assert not in_test_module("Runner.tests")  # a method named `tests`
