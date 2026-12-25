"""Issue to code: what an issue says (traces, names, paths, errors), mapping it to this checkout,
choosing and ordering the places, and the tests around them."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from glowfin.explore import issues
from glowfin.explore.issues import (
    FileIndex,
    Frame,
    Issue,
    IssueFetchError,
    extract_signals,
    fetch_issue,
    is_issue_url,
    issue_from_text,
    issue_markdown,
    issue_payload,
    locate,
    search_query,
)
from glowfin.ingestion.chunker import IndexChunk
from glowfin.retrieval.glossary import Glossary, Term
from glowfin.storage.metadata import FileRecord, RepoRecord
from glowfin.storage.symbols import DefRow, RefRow, SymbolTable

PY_TRACE = """\
Traceback (most recent call last):
  File "/home/me/app.py", line 12, in <module>
    app.run()
  File "/venv/lib/python3.12/site-packages/flask/app.py", line 1498, in wsgi_app
    response = self.full_dispatch_request()
  File "/venv/lib/python3.12/site-packages/flask/app.py", line 1078, in finalize_request
    response = self.make_response(rv)
TypeError: The view function did not return a valid response tuple.
"""

GO_TRACE = """\
panic: runtime error: invalid memory address or nil pointer dereference
goroutine 1 [running]:
github.com/prometheus/prometheus/rules.(*Manager).Update(0xc000123456, 0x3b9aca00)
	/home/ci/go/src/github.com/prometheus/prometheus/rules/manager.go:301 +0x1d4
main.main()
	/home/ci/go/src/github.com/prometheus/prometheus/cmd/prometheus/main.go:1288 +0x3a5
"""


def test_python_frames_mark_the_innermost_last() -> None:
    signals = extract_signals(Issue("Crash", f"```\n{PY_TRACE}```"))
    frames = [(f.path.rsplit("/", 2)[-2:], f.line, f.function, f.innermost) for f in signals.frames]
    assert frames == [
        (["me", "app.py"], 12, "<module>", False),
        (["flask", "app.py"], 1498, "wsgi_app", False),
        (["flask", "app.py"], 1078, "finalize_request", True),
    ]
    assert signals.literals == ["The view function did not return a valid response tuple"]


def test_go_frames_take_the_function_from_the_line_above() -> None:
    frames = extract_signals(Issue("panic in rules", GO_TRACE)).frames
    assert [(f.path.split("prometheus/prometheus/")[-1], f.line, f.function, f.innermost)
            for f in frames] == [
        ("rules/manager.go", 301, "Update", True),
        ("cmd/prometheus/main.go", 1288, "main", False),
    ]  # fmt: skip


def test_jvm_js_rust_and_ruby_frames() -> None:
    text = (
        "java.lang.IllegalStateException: Expected BEGIN_OBJECT but was STRING\n"
        "\tat com.google.gson.internal.bind.ReflectiveTypeAdapterFactory$Adapter.read("
        "ReflectiveTypeAdapterFactory.java:397)\n"
        "\tat com.google.gson.Gson.fromJson(Gson.java:1227)\n\n"
        "TypeError: x is not a function\n"
        "    at resolvePlugins (/app/node_modules/vite/dist/node/chunks/dep.js:12:5)\n"
        "    at createServer (packages/vite/src/node/server/index.ts:420:11)\n\n"
        "thread 'main' panicked at crates/core/flags/hiargs.rs:212:9:\n\n"
        "lib/jekyll/site.rb:86:in `process'\n"
    )
    frames = {
        (f.path, f.line): (f.function, f.innermost)
        for f in extract_signals(Issue("x", text)).frames
    }
    assert frames[("com/google/gson/internal/bind/ReflectiveTypeAdapterFactory.java", 397)] == (
        "read",
        True,
    )
    assert frames[("com/google/gson/Gson.java", 1227)] == ("fromJson", False)
    assert frames[("packages/vite/src/node/server/index.ts", 420)] == ("createServer", False)
    assert frames[("/app/node_modules/vite/dist/node/chunks/dep.js", 12)][0] == "resolvePlugins"
    assert ("crates/core/flags/hiargs.rs", 212) in frames
    assert frames[("lib/jekyll/site.rb", 86)][0] == "process"


def test_names_paths_and_calls_in_code_blocks() -> None:
    issue = Issue(
        "`Flask.make_response` ignores status from a tuple",
        "When `max_age` is set in src/flask/helpers.py the parse_args() call fails.\n\n"
        "```python\napp = Flask(__name__)\nsend_file(path, max_age=10)\n```\n"
        "<!-- template: please describe `nothing_here` -->",
    )
    signals = extract_signals(issue)
    names = dict(signals.names)
    assert names["Flask.make_response"] == pytest.approx(issues.W_NAME * 1.25)  # in the title
    assert names["max_age"] == issues.W_NAME and names["parse_args"] == issues.W_NAME
    assert names["send_file"] == issues.W_NAME_IN_BLOCK and names["Flask"] == issues.W_NAME_IN_BLOCK
    assert "nothing_here" not in names  # inside an HTML comment (an issue template's hint)
    assert signals.paths == ["src/flask/helpers.py"]


def test_the_search_query_is_the_title_and_the_error_messages() -> None:
    issue = Issue("Redirects lose the fragment", "After a redirect the `#part` is dropped.")
    signals = extract_signals(Issue("x", "ValueError: Invalid header value"))
    assert search_query(issue, signals) == 'Redirects lose the fragment "Invalid header value"'


def test_links_mentions_and_urls() -> None:
    signals = extract_signals(
        Issue(
            "Wrong default",
            "See https://github.com/pallets/flask/blob/3.1.x/src/flask/helpers.py#L45-L50 "
            "and https://github.com/pallets/flask/blob/main/src/flask/app.py, as @octo_cat said "
            "on prow.k8s.io (`@app.route` is fine).",
        )
    )
    assert signals.links == [("pallets/flask", "src/flask/helpers.py", 45)]
    assert signals.paths == ["src/flask/app.py"]
    assert "octo_cat" not in dict(signals.names) and "prow.k8s.io" not in dict(signals.names)


def test_pasted_text_and_links() -> None:
    issue = issue_from_text("## Crash on start\n\nIt crashes.\n")
    assert (issue.title, issue.body) == ("Crash on start", "It crashes.")
    assert is_issue_url("https://github.com/pallets/flask/issues/5916")
    assert is_issue_url("https://github.com/o/r/pull/12#issuecomment-1")
    assert not is_issue_url("https://github.com/o/r/discussions/3")
    assert not is_issue_url("fix the crash in https://github.com/o/r/issues/3 please")


def test_paths_map_to_this_checkout_by_their_longest_unique_ending() -> None:
    index = FileIndex(
        ["src/flask/app.py", "src/flask/sansio/app.py", "src/flask/helpers.py", "tests/app.py"]
    )
    assert index.find("/venv/lib/python3.12/site-packages/flask/app.py") == "src/flask/app.py"
    assert index.find("C:\\work\\flask\\sansio\\app.py") == "src/flask/sansio/app.py"
    assert index.find("./src/flask/helpers.py") == "src/flask/helpers.py"
    assert index.find("helpers.py") == "src/flask/helpers.py"
    assert index.find("app.py") is None  # several files have that name
    assert index.find("other/thing.py") is None
    assert index.find("/home/me/helpers.py") is None  # someone's script, not src/flask/
    top = FileIndex(["router.py", "pkg/router.py"])
    assert top.find("/srv/checkout/router.py") == "router.py"  # a top-level file has no folder
    assert top.find("/srv/checkout/pkg/router.py") == "pkg/router.py"


# --- choosing places ---------------------------------------------------------------------------


def _table() -> SymbolTable:
    defs = [
        DefRow("src/flask/app.py", "Flask", "", "class", 1, 400, "c1"),
        DefRow("src/flask/app.py", "finalize_request", "Flask", "method", 100, 130, "c2"),
        DefRow("src/flask/app.py", "make_response", "Flask", "method", 200, 300, "c3"),
        DefRow("src/flask/helpers.py", "make_response", "", "function", 10, 30, "c4"),
        DefRow("src/flask/helpers.py", "send_file", "", "function", 40, 80, "c5"),
        DefRow("tests/test_basic.py", "test_response_types", "", "function", 5, 40, "t1"),
        DefRow("tests/test_helpers.py", "test_send_file", "", "function", 5, 20, "t2"),
    ]
    refs = [
        RefRow("src/flask/app.py", "c2", "make_response", "self", 120),
        RefRow("tests/test_basic.py", "t1", "make_response", "app", 12),
        RefRow("tests/test_basic.py", "t1", "finalize_request", "app", 20),
        RefRow("tests/test_helpers.py", "t2", "send_file", "flask", 8),
    ]
    imports = [("tests/test_helpers.py", "flask", "flask", "")]
    return SymbolTable(defs, refs, imports)


class FakeMetadata:
    def __init__(self, files: list[str]) -> None:
        self.files = files

    def list_files(self, repo_id: str) -> list[FileRecord]:
        return [FileRecord(repo_id, f, "python", 1, "") for f in self.files]


def chunk(file: str, start: int, body: str, name: str = "", kind: str = "module") -> IndexChunk:
    end = start + body.count("\n")
    return IndexChunk(file, name, kind, "", "", body, start, end, "python", 10)


class FakeStore:
    """The chunk store's text and keyword search over a few chunks."""

    def __init__(self, chunks: list[IndexChunk]) -> None:
        self.chunks = chunks

    def search_literals(self, texts: list[str], limit: int = 200, **_: Any) -> list[IndexChunk]:
        return [c for c in self.chunks if any(t in c.body for t in texts)][:limit]

    def search_keywords(self, tokens: list[str], top_k: int = 20, **_: Any) -> list[IndexChunk]:
        return []


@pytest.fixture()
def store() -> FakeStore:
    return FakeStore([])


@pytest.fixture()
def state(monkeypatch: pytest.MonkeyPatch, store: FakeStore) -> Any:
    import glowfin.api.engine

    async def no_search(*args: Any, **kwargs: Any) -> Any:
        return SimpleNamespace(chunks=[])

    monkeypatch.setattr(glowfin.api.engine, "retrieve_context", no_search)
    monkeypatch.setattr(issues, "_store", lambda state, repo: store)
    table = _table()
    files = sorted({d.file for d in table.defs})
    return SimpleNamespace(
        symbol_table=lambda repo_id: table,
        metadata=FakeMetadata(files),
        glossary=lambda repo_id: Glossary(
            [
                Term("FMR", ("make_response",), "test"),
                Term("SF", ("send_file",), "test"),
                Term("finishing touches", ("finalize_request",), "test"),
            ]
        ),
    )


REPO = RepoRecord(id="r1", name="flask", source="/nonexistent", status="ready")
ISSUE_URL = "https://github.com/pallets/flask/issues/7"


async def test_a_trace_and_names_choose_the_places_in_reading_order(state: Any) -> None:
    issue = Issue(
        "make_response fails for tuples",
        f"```\n{PY_TRACE}```\nCalling `Flask.make_response` with a tuple breaks.",
    )
    result = await locate(state, REPO, issue)
    # The title's bare `make_response` may also be the helper; that counts least.
    assert [p.stop.name for p in result.places] == [
        "Flask.finalize_request",
        "Flask.make_response",
        "make_response",
    ]
    # The innermost frame of the trace beats the name the reporter suspects.
    assert result.start is not None and result.start.stop.name == "Flask.finalize_request"
    reasons = {p.stop.name: p.reasons for p in result.places}
    assert reasons["Flask.finalize_request"] == ["in the stack trace (app.py:1078)"]
    assert "the issue names `Flask.make_response`" in reasons["Flask.make_response"]
    # `app.make_response` in the test may be either definition, so only the unique call counts.
    assert [(t.name, t.covers) for t in result.tests] == [
        ("test_response_types", ["Flask.finalize_request"])
    ]
    assert result.missing == []  # /home/me/app.py is the reporter's own script


async def test_a_frame_whose_line_moved_finds_its_function_by_name(state: Any) -> None:
    trace = 'File "/x/site-packages/flask/helpers.py", line 999, in send_file\n'
    result = await locate(state, REPO, Issue("send_file breaks", f"```\n{trace}```"))
    assert [p.stop.name for p in result.places] == ["send_file"]
    assert result.test_files == [] and [t.name for t in result.tests] == ["test_send_file"]


async def test_ambiguous_names_and_missing_files(state: Any) -> None:
    issue = Issue(
        "Problem in `make_response`",
        "See src/flask/gone.py and `helpers.make_response`.",
    )
    result = await locate(state, REPO, issue)
    names = {p.stop.name: p.reasons for p in result.places}
    # The bare name points at both definitions; `helpers.make_response` at the module's.
    assert set(names) == {"Flask.make_response", "make_response"}
    assert result.start is not None and result.start.stop.file == "src/flask/helpers.py"
    assert result.missing == ["src/flask/gone.py"]


async def test_a_constant_is_found_where_the_code_declares_it(state: Any, store: FakeStore) -> None:
    store.chunks = [
        chunk(
            "src/flask/app.py",
            48,
            "    #: docs\n    SEND_FILE_MAX_AGE: int | None = (\n        None\n    )\n",
        ),
        chunk("src/flask/helpers.py", 40, "def send_file():\n    return app.SEND_FILE_MAX_AGE\n"),
        chunk("tests/test_basic.py", 5, "SEND_FILE_MAX_AGE = 1\n"),
    ]
    result = await locate(state, REPO, Issue("`SEND_FILE_MAX_AGE` is ignored"))
    first = result.places[0]
    assert (first.stop.name, first.stop.kind, first.stop.start, first.stop.end) == (
        "SEND_FILE_MAX_AGE",
        "constant",
        49,  # not in the 400-line class around it, and not the test's
        51,
    )
    assert first.reasons == ["declares `SEND_FILE_MAX_AGE`"]


async def test_a_name_used_all_over_the_code_counts_less(state: Any, store: FakeStore) -> None:
    store.chunks = [chunk(f"src/flask/m{i}.py", 1, "from flask import Flask\n") for i in range(12)]
    result = await locate(state, REPO, Issue("`Flask` and `send_file` misbehave"))
    scores = {p.stop.name: p.score for p in result.places}
    assert scores["send_file"] == pytest.approx(issues.W_NAME * 1.25)
    assert scores["Flask"] == pytest.approx(issues.W_NAME * 1.25 * 0.5)  # in 12 files: half


async def test_the_innermost_frame_in_this_repository_counts_most(state: Any) -> None:
    trace = (
        'File "/srv/app/src/flask/app.py", line 1078, in finalize_request\n'
        'File "/srv/app/src/flask/helpers.py", line 50, in send_file\n'
        'File "/venv/lib/python3.12/site-packages/werkzeug/utils.py", line 9, in send_file\n'
    )
    result = await locate(state, REPO, Issue("Crash", f"```\n{trace}```"))
    scores = {p.stop.name: p.score for p in result.places}
    assert scores["send_file"] == issues.W_FRAME + issues.W_FRAME_INNERMOST  # werkzeug's isn't
    assert scores["Flask.finalize_request"] == issues.W_FRAME


async def test_a_qualified_name_counts_fully_however_common_its_last_part(
    state: Any, store: FakeStore
) -> None:
    store.chunks = [chunk(f"src/m{i}.py", 1, "x.make_response()\n") for i in range(30)]
    result = await locate(state, REPO, Issue("`Flask.make_response` and `send_file`"))
    scores = {p.stop.name: p.score for p in result.places}
    assert scores["Flask.make_response"] == pytest.approx(issues.W_NAME * 1.25)


async def test_the_projects_terms_count_as_the_names_they_mean(state: Any) -> None:
    result = await locate(state, REPO, Issue("SF hangs", "Only when SF streams."))
    assert [(p.stop.name, p.reasons) for p in result.places] == [
        ("send_file", ["the issue says SF (`send_file`)"])
    ]
    assert result.places[0].score == pytest.approx(issues.W_NAME * 1.25)  # in the title


async def test_a_term_in_plain_words_counts_less_than_an_abbreviation(state: Any) -> None:
    result = await locate(state, REPO, Issue("SF hangs", "Seen after the finishing touches."))
    scores = {p.stop.name: p.score for p in result.places}
    assert scores == {
        "send_file": pytest.approx(issues.W_NAME * 1.25),
        "Flask.finalize_request": pytest.approx(issues.W_PHRASE),  # how people say it
    }


async def test_a_permalink_points_at_its_definition(state: Any) -> None:
    link = "https://github.com/pallets/flask/blob/main/src/flask/helpers.py#L45"
    result = await locate(
        state, REPO, Issue("Caching", f"The age is read at {link}.", url=ISSUE_URL)
    )
    assert [(p.stop.name, p.reasons) for p in result.places] == [
        ("send_file", ["linked in the issue (helpers.py:45)"])
    ]
    other = await locate(
        state, REPO, Issue("Caching", link.replace("pallets/flask", "x/y"), url=ISSUE_URL)
    )
    assert other.places == []  # another repository's file of the same name


async def test_nothing_found_reads_as_such(state: Any) -> None:
    result = await locate(state, REPO, Issue("The logo is blurry", "On the website."))
    payload = issue_payload(SimpleNamespace(), REPO, result)
    assert payload["places"] == [] and payload["start"] is None
    assert "Nothing in flask matches this issue." in issue_markdown(payload)


async def test_markdown_lists_the_path_tests_and_missing_names(state: Any) -> None:
    issue = Issue(
        "Crash",
        f"```\n{PY_TRACE}```\nAlso see src/flask/gone.py.",
        url="https://github.com/pallets/flask/issues/1",
        number=1,
    )
    payload = issue_payload(SimpleNamespace(), REPO, await locate(state, REPO, issue))
    text = issue_markdown(payload)
    assert text.startswith(
        "# Where to look: [#1: Crash](https://github.com/pallets/flask/issues/1)"
    )
    assert "Start with `Flask.finalize_request` in `src/flask/app.py:100`." in text
    assert (
        "1. **`Flask.finalize_request`** (method), `src/flask/app.py:100-130`: in the stack" in text
    )
    assert (
        "- `test_response_types`, `tests/test_basic.py:5`: calls `Flask.finalize_request`" in text
    )
    assert text.rstrip().endswith(
        "Named in the issue but not in this checkout: `src/flask/gone.py`."
    )


async def test_a_file_name_in_an_issue_cannot_hold_a_link(state: Any) -> None:
    name = "x/` <a href=https://site.example>y</a> @octocat `/z.py"
    trace = f'Traceback (most recent call last):\n  File "{name}", line 3, in f\nKeyError: 1\n'
    issue = Issue("Crash", f"```\n{PY_TRACE}```\n\n```\n{trace}```")
    payload = issue_payload(SimpleNamespace(), REPO, await locate(state, REPO, issue))
    assert payload["missing"] == [f"{name}:3"]
    assert issue_markdown(payload).rstrip().endswith(f"in this checkout: ``{name}:3``.")


# --- fetching ----------------------------------------------------------------------------------


class Response:
    def __init__(self, status: int, data: Any = None) -> None:
        self.status_code = status
        self._data = data

    def json(self) -> Any:
        return self._data


def test_fetch_without_the_github_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx

    monkeypatch.setattr(issues.shutil, "which", lambda name: None)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    calls: list[str] = []

    def get(url: str, **kwargs: Any) -> Response:
        calls.append(url)
        if url.endswith("/comments?per_page=10"):
            return Response(200, [{"body": "It's in `send_file`."}])
        return Response(200, {"title": "T", "body": "B", "comments": 1, "html_url": "https://h"})

    monkeypatch.setattr(httpx, "get", get)
    issue = fetch_issue("https://github.com/o/r/issues/7")
    assert (issue.title, issue.body, issue.comments, issue.number) == (
        "T",
        "B",
        ["It's in `send_file`."],
        7,
    )
    assert calls[0] == "https://api.github.com/repos/o/r/issues/7"

    monkeypatch.setattr(httpx, "get", lambda url, **kw: Response(404))
    with pytest.raises(IssueFetchError, match="If the repository is private, set GITHUB_TOKEN"):
        fetch_issue("https://github.com/o/r/issues/7")
    monkeypatch.setattr(httpx, "get", lambda url, **kw: Response(403))
    with pytest.raises(IssueFetchError, match="rate limit"):
        fetch_issue("https://github.com/o/r/issues/7")
    with pytest.raises(IssueFetchError, match="paste the issue's text"):
        fetch_issue("https://gitlab.com/o/r/-/issues/7")


def test_tokens_go_only_to_github_and_the_server_the_user_named(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import httpx

    monkeypatch.setattr(issues.shutil, "which", lambda name: None)
    monkeypatch.setenv("GITHUB_TOKEN", "github-token")
    monkeypatch.setenv("GH_ENTERPRISE_TOKEN", "enterprise-token")
    monkeypatch.delenv("GH_HOST", raising=False)
    sent: list[tuple[str, str | None]] = []

    def get(url: str, headers: dict[str, str], **kwargs: Any) -> Response:
        sent.append((url.split("/repos/")[0], headers.get("Authorization")))
        return Response(200, {"title": "T", "body": "B"})

    monkeypatch.setattr(httpx, "get", get)
    for host in ("evil.example", "github.com.evil.example", "github.com@evil.example"):
        with pytest.raises(IssueFetchError, match="doesn't know"):
            fetch_issue(f"https://{host}/o/r/issues/7")
    assert sent == []

    fetch_issue("https://GitHub.com/o/r/issues/7")
    monkeypatch.setenv("GH_HOST", "git.corp.example")
    fetch_issue("https://git.corp.example/o/r/issues/7")
    assert sent == [
        ("https://api.github.com", "Bearer github-token"),
        ("https://git.corp.example/api/v3", "Bearer enterprise-token"),
    ]


def test_the_github_cli_gets_no_tokens_for_a_server_the_user_did_not_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess

    tokens = ("GITHUB_TOKEN", "GH_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")
    for name in tokens:
        monkeypatch.setenv(name, "secret")
    monkeypatch.delenv("GH_HOST", raising=False)
    monkeypatch.setattr(issues.shutil, "which", lambda name: "/usr/bin/gh")
    calls: list[tuple[str, int]] = []

    def run(args: list[str], env: dict[str, str], **kwargs: Any) -> Any:
        calls.append((args[args.index("--hostname") + 1], sum(name in env for name in tokens)))
        assert "PATH" in env
        return subprocess.CompletedProcess(args, 0, '{"title": "T", "body": "B"}', "")

    monkeypatch.setattr(issues.subprocess, "run", run)
    fetch_issue("https://evil.example/o/r/issues/7")
    fetch_issue("https://github.com/o/r/issues/7")
    monkeypatch.setenv("GH_HOST", "git.corp.example")
    fetch_issue("https://git.corp.example/o/r/issues/7")
    assert calls == [("evil.example", 0), ("github.com", 4), ("git.corp.example", 4)]


def test_frame_is_hashable_and_plain() -> None:
    assert Frame("a.py", 1) == Frame("a.py", 1) and Path("a.py").suffix == ".py"
