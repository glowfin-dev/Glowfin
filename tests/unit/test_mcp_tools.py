"""The MCP tools on a fake engine: which repository a call means, reading code safely, symbol
lookup, answers, fact-checks and drift reports as the model sees them."""

from __future__ import annotations

import hashlib
import json
import subprocess
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from glowfin.config import IndexConfig, RetrievalConfig
from glowfin.ingestion.chunker import IndexChunk
from glowfin.mcp import tools as mcp_tools
from glowfin.mcp.protocol import Progress, ToolError, invalid_arguments
from glowfin.mcp.tools import Engine, Tools, build, changed_since_indexed
from glowfin.storage.chunks import ChunkStore
from glowfin.storage.metadata import FileRecord, RepoRecord
from glowfin.storage.symbols import DefRow, RefRow, SymbolTable


@dataclass
class FakeMetadata:
    repos: list[RepoRecord]
    files: list[FileRecord] = field(default_factory=list)
    report: dict[str, Any] | None = None
    report_time: str | None = None

    def list_repos(self) -> list[RepoRecord]:
        return list(self.repos)

    def list_files(self, repo_id: str) -> list[FileRecord]:
        return [f for f in self.files if f.repo_id == repo_id]

    def latest_drift_report(self, repo_id: str) -> dict[str, Any] | None:
        return self.report

    def latest_drift_report_time(self, repo_id: str) -> str | None:
        return self.report_time


class FakeState:
    def __init__(self, metadata: FakeMetadata, symbols: SymbolTable | None = None) -> None:
        self.metadata = metadata
        self.symbols = symbols
        self.data_dir = Path("/nonexistent")
        self.config = SimpleNamespace(index=IndexConfig())

    def symbol_table(self, repo_id: str) -> SymbolTable | None:
        return self.symbols


def repo(tmp: Path, name: str, **kwargs: Any) -> RepoRecord:
    folder = tmp / name
    folder.mkdir(parents=True, exist_ok=True)
    kwargs.setdefault("status", "ready")
    return RepoRecord(
        id=hashlib.sha1(name.encode()).hexdigest(), name=name, source=str(folder), **kwargs
    )


def engine_for(state: FakeState, cwd: Path, default: str | None = None) -> Engine:
    engine = Engine(default, cwd)
    engine._state = state  # type: ignore[assignment]
    return engine


@pytest.fixture(autouse=True)
def current_indexes(monkeypatch: pytest.MonkeyPatch) -> None:
    import glowfin.api.engine

    monkeypatch.setattr(glowfin.api.engine, "index_problem", lambda state, record: None)


def no_progress() -> Progress:
    return Progress()


# --- which repository -------------------------------------------------------------------------


def test_the_workspace_is_the_clients_root_first_then_the_start_folder(tmp_path: Path) -> None:
    a, b = repo(tmp_path, "alpha"), repo(tmp_path, "beta")
    state = FakeState(FakeMetadata([a, b]))
    (tmp_path / "beta" / "src").mkdir()
    engine = engine_for(state, tmp_path / "alpha")
    assert engine.find(state, None).name == "alpha"  # type: ignore[arg-type]
    engine.roots = lambda: [tmp_path / "beta" / "src"]
    assert engine.find(state, None).name == "beta"  # type: ignore[arg-type]


def test_a_named_repository_wins_over_the_default_and_the_workspace(tmp_path: Path) -> None:
    a, b = repo(tmp_path, "alpha"), repo(tmp_path, "beta")
    state = FakeState(FakeMetadata([a, b]))
    engine = engine_for(state, tmp_path / "alpha", default="beta")
    assert engine.find(state, None).name == "beta"  # type: ignore[arg-type]
    assert engine.find(state, "alpha").name == "alpha"  # type: ignore[arg-type]
    assert engine.find(state, a.id[:6]).name == "alpha"  # type: ignore[arg-type]


def test_an_unknown_repository_lists_what_is_indexed(tmp_path: Path) -> None:
    state = FakeState(FakeMetadata([repo(tmp_path, "beta"), repo(tmp_path, "alpha")]))
    engine = engine_for(state, tmp_path)
    with pytest.raises(ToolError, match=r"matches 'gamma'\. Indexed: alpha, beta\. Call index_"):
        engine.find(state, "gamma")  # type: ignore[arg-type]
    with pytest.raises(ToolError, match=r"The workspace \(.+\) isn't in an indexed repository"):
        engine.find(state, None)  # type: ignore[arg-type]


def test_an_ambiguous_name_asks_for_an_id(tmp_path: Path) -> None:
    one = repo(tmp_path, "one")
    two = RepoRecord(id="f" * 40, name="one", source=str(tmp_path / "elsewhere"), status="ready")
    state = FakeState(FakeMetadata([one, two]))
    with pytest.raises(ToolError, match="Name one by its id: one"):
        engine_for(state, tmp_path).find(state, "one")  # type: ignore[arg-type]


@pytest.mark.parametrize("target", ["https://github.com/ann/api", "ann/api", "api"])
async def test_indexing_an_ambiguous_repository_asks_for_an_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    from glowfin.storage import lookup

    monkeypatch.setattr(lookup, "_repo_web_key", lambda repo: "github.com/ann/api")
    monkeypatch.setattr(lookup, "_repo_web_port", lambda repo: None)
    monkeypatch.chdir(tmp_path)
    records = [
        RepoRecord(id=letter * 40, name="api", source=str(tmp_path / letter), status="ready")
        for letter in "ab"
    ]
    tools = Tools(engine_for(FakeState(FakeMetadata(records)), tmp_path))
    with pytest.raises(ToolError) as raised:
        await tools.index_repository({"path": target}, no_progress())
    assert str(raised.value) == (
        f"{target!r} matches 2 repositories. Name one by its id: api (aaaaaaaa), api (bbbbbbbb)."
    )


def test_indexing_without_a_path_uses_the_servers_repository(tmp_path: Path) -> None:
    demo, other = repo(tmp_path, "demo"), repo(tmp_path, "other")
    state = FakeState(FakeMetadata([demo, other]))

    def source(default: str | None, path: str | None = None) -> tuple[str, str | None]:
        tools = Tools(engine_for(state, tmp_path / "other", default=default))
        return tools._source(state, path)[:2]  # type: ignore[arg-type]

    assert source("demo") == (demo.source, demo.id)
    assert source(demo.id[:8]) == (demo.source, demo.id)
    assert source("demo", other.source)[0] == str(Path(other.source).resolve())
    assert source(None) == (other.source, other.id)


def test_indexing_without_a_path_indexes_a_new_folder_given_as_repo(tmp_path: Path) -> None:
    other = repo(tmp_path, "other")
    (tmp_path / "new").mkdir()
    state = FakeState(FakeMetadata([other]))
    tools = Tools(engine_for(state, tmp_path / "other", default=str(tmp_path / "new")))
    expected = (str((tmp_path / "new").resolve()), None, None)
    assert tools._source(state, None) == expected  # type: ignore[arg-type]


def test_indexing_without_a_path_reports_a_server_repository_it_cannot_use(
    tmp_path: Path,
) -> None:
    other = repo(tmp_path, "other")
    gone = RepoRecord(id="f" * 40, name="gone", source=str(tmp_path / "gone"), status="ready")
    state = FakeState(FakeMetadata([other, gone]))
    for default, message in [("gone", "no longer exists"), ("typo", "neither a folder")]:
        tools = Tools(engine_for(state, tmp_path / "other", default=default))
        with pytest.raises(ToolError, match=message):
            tools._source(state, None)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("status", "message"),
    [("indexing", "still being indexed"), ("error", r"Indexing alpha failed \(disk full\)")],
)
async def test_repositories_that_cannot_answer_yet_say_why(
    tmp_path: Path, status: str, message: str
) -> None:
    record = repo(tmp_path, "alpha", status=status, error="disk full")
    engine = engine_for(FakeState(FakeMetadata([record])), tmp_path / "alpha")
    with pytest.raises(ToolError, match=message):
        await engine.repo(None)


async def test_an_outdated_index_asks_for_a_full_rebuild(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import glowfin.api.engine

    monkeypatch.setattr(
        glowfin.api.engine, "index_problem", lambda s, r: "Built by an old version."
    )
    engine = engine_for(FakeState(FakeMetadata([repo(tmp_path, "alpha")])), tmp_path / "alpha")
    with pytest.raises(ToolError, match=r"old version\. Call index_repository with full=true"):
        await engine.repo(None)


async def test_list_repositories_marks_the_workspace(tmp_path: Path) -> None:
    a = repo(tmp_path, "alpha", num_files=3, num_chunks=40, head_sha="abcdef1234567")
    b = repo(tmp_path, "Beta")
    engine = engine_for(FakeState(FakeMetadata([b, a])), tmp_path / "alpha")
    result = await Tools(engine).list_repositories({}, no_progress())
    assert result.text.splitlines() == [
        "2 indexed repositories:",
        f"- alpha (the workspace): {a.source}, ready, 3 files, 40 sections, commit abcdef1234",
        f"- Beta: {b.source}, ready, 0 files, 0 sections",
    ]
    assert result.data is not None
    assert [r["is_workspace"] for r in result.data["repositories"]] == [True, False]


# --- reading code -----------------------------------------------------------------------------


@pytest.fixture()
def code_repo(tmp_path: Path) -> tuple[Engine, RepoRecord]:
    record = repo(tmp_path, "proj")
    root = Path(record.source)
    (root / "pkg").mkdir()
    (root / "pkg" / "mod.py").write_text("".join(f"line {n}\n" for n in range(1, 11)))
    (root / "big.txt").write_text("".join(f"{n}\n" for n in range(1, 1001)))
    (root / "blob.bin").write_bytes(b"\x00\x01binary")
    (root / ".git").mkdir()
    (root / ".git" / "config").write_text("[core]\n")
    (tmp_path / "secret.txt").write_text("outside\n")
    return engine_for(FakeState(FakeMetadata([record])), root), record


async def test_read_code_returns_numbered_lines_and_where_to_go_on(
    code_repo: tuple[Engine, RepoRecord],
) -> None:
    engine, record = code_repo
    result = await Tools(engine).read_code(
        {"path": "pkg/mod.py", "start": 3, "end": 5}, no_progress()
    )
    assert result.text == (
        "pkg/mod.py, lines 3-5 of 10:\n```python\n3  line 3\n4  line 4\n5  line 5\n```\n\n"
        "5 more lines; read on with start=6."
    )
    assert result.data is not None
    assert result.data["code"] == "line 3\nline 4\nline 5" and result.data["permalink"] is None
    absolute = str(Path(record.source) / "pkg" / "mod.py")
    whole = await Tools(engine).read_code({"path": absolute}, no_progress())
    assert whole.text.startswith("pkg/mod.py, lines 1-10 of 10:") and "more lines" not in whole.text


async def test_read_code_is_capped(code_repo: tuple[Engine, RepoRecord]) -> None:
    engine, _ = code_repo
    result = await Tools(engine).read_code({"path": "big.txt", "end": 1000}, no_progress())
    assert result.data is not None and result.data["end"] == 400
    assert result.text.endswith("600 more lines; read on with start=401.")


@pytest.mark.parametrize(
    ("args", "message"),
    [
        ({"path": "../secret.txt"}, "outside the repository"),
        ({"path": "/etc/passwd"}, "outside the repository"),
        ({"path": ".git/config"}, "No file '.git/config'"),
        ({"path": "pkg"}, "No file 'pkg'"),
        ({"path": "missing.py"}, "No file 'missing.py'"),
        ({"path": "blob.bin"}, "binary file"),
        ({"path": "pkg/mod.py", "start": 11}, "has 10 lines; `start` is past the end"),
        ({"path": "pkg/mod.py", "start": 5, "end": 2}, r"`end` \(2\) is before `start` \(5\)"),
    ],
)
async def test_read_code_refuses_what_it_should_not_read(
    code_repo: tuple[Engine, RepoRecord], args: dict[str, Any], message: str
) -> None:
    engine, _ = code_repo
    with pytest.raises(ToolError, match=message):
        await Tools(engine).read_code(args, no_progress())


@pytest.mark.parametrize("tool", ["read_code", "ask"])
async def test_ignored_files_are_refused(tmp_path: Path, tool: str) -> None:
    record = repo(tmp_path, "proj")
    root = Path(record.source)
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    (root / ".gitignore").write_text(".env\nlocal/\n")
    (root / ".glowfinignore").write_text("private.md\n")
    (root / "local").mkdir()
    for hidden in (".env", "local/keys.py", "private.md"):
        (root / hidden).write_text("KEY=value\n")
    refused = [".env", "local/keys.py", "private.md", str(root / ".env")]
    try:
        (root / "link.py").symlink_to(root / ".env")
        refused.append("link.py")
    except OSError:  # Windows, without the right to make links
        pass
    engine = engine_for(FakeState(FakeMetadata([record])), root)
    for hidden in refused:
        with pytest.raises(ToolError, match="is ignored") as error:
            args = {"path": hidden, "question": "What is the key?"}
            await getattr(Tools(engine), tool)(args, no_progress())
        assert "value" not in str(error.value)


async def test_a_custom_ignore_file_is_used(tmp_path: Path) -> None:
    record = repo(tmp_path, "proj")
    root = Path(record.source)
    (root / "custom.ignore").write_text("private.md\n")
    (root / "private.md").write_text("KEY=value\n")
    state = FakeState(FakeMetadata([record]))
    state.config.index.ignore_file = "custom.ignore"
    with pytest.raises(ToolError, match="is ignored"):
        await Tools(engine_for(state, root)).read_code({"path": "private.md"}, no_progress())


async def test_files_git_shows_are_read_even_when_not_indexed(tmp_path: Path) -> None:
    record = repo(tmp_path, "proj")
    root = Path(record.source)
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    (root / ".gitignore").write_text("*.log\n")
    for shown in ("new.py", "kept.log", "vendor/dep.go"):
        (root / shown).parent.mkdir(exist_ok=True)
        (root / shown).write_text("shown\n")
    subprocess.run(["git", "-C", str(root), "add", "-f", "kept.log"], check=True)
    engine = engine_for(FakeState(FakeMetadata([record])), root)
    for shown in ("new.py", "kept.log", "vendor/dep.go"):
        result = await Tools(engine).read_code({"path": shown}, no_progress())
        assert "shown" in result.text


async def test_a_nested_checkout_keeps_its_own_ignore_rules(tmp_path: Path) -> None:
    record = repo(tmp_path, "proj")
    root = Path(record.source)
    for folder in (root, root / "sub"):
        subprocess.run(["git", "init", "-q", str(folder)], check=True)
    (root / "sub" / ".gitignore").write_text(".env\n")
    (root / "sub" / ".env").write_text("KEY=value\n")
    (root / "sub" / "mod.py").write_text("shown\n")
    engine = engine_for(FakeState(FakeMetadata([record])), root)
    result = await Tools(engine).read_code({"path": "sub/mod.py"}, no_progress())
    assert "shown" in result.text
    with pytest.raises(ToolError, match="is ignored"):
        await Tools(engine).read_code({"path": "sub/.env"}, no_progress())


def test_changed_since_indexed_compares_with_the_indexed_text(tmp_path: Path) -> None:
    record = repo(tmp_path, "proj")
    root = Path(record.source)
    texts = {"same.py": "x = 1\n", "edited.py": "y = 2\n", "gone.py": "z = 3\n"}
    files = [
        FileRecord(record.id, path, "python", 1, hashlib.sha256(text.encode()).hexdigest())
        for path, text in texts.items()
    ]
    # Bytes, so Windows doesn't turn the newline into \r\n and change the file.
    (root / "same.py").write_bytes(texts["same.py"].encode())
    (root / "edited.py").write_bytes(b"y = 3\n")
    state = FakeState(FakeMetadata([record], files))
    changed = changed_since_indexed(state, record, set(texts))  # type: ignore[arg-type]
    assert changed == {"edited.py", "gone.py"}


# --- symbols ----------------------------------------------------------------------------------


def as_indexed(record: RepoRecord) -> list[FileRecord]:
    """File records saying every file under the repository is unchanged since indexing."""
    root = Path(record.source)
    return [
        FileRecord(
            record.id,
            path.relative_to(root).as_posix(),
            "python",
            1,
            hashlib.sha256(path.read_bytes().decode("utf-8").encode()).hexdigest(),
        )
        for path in root.rglob("*.py")
    ]


def symbols_fixture(root: Path) -> SymbolTable:
    (root / "src").mkdir()
    (root / "tests").mkdir()
    (root / "src" / "app.py").write_text(
        "class Flask:\n    def make_response(self, rv):\n        return Response(rv)\n\n"
        "    def dispatch(self):\n        return self.make_response(1)\n"
    )
    (root / "src" / "helpers.py").write_text("def make_response(*args):\n    return args\n")
    (root / "tests" / "test_app.py").write_text(
        "class Flask:\n    def make_response(self):\n        pass\n"
    )
    defs = [
        DefRow("src/helpers.py", "make_response", "", "function", 1, 2, "c-helper"),
        DefRow("tests/test_app.py", "make_response", "Flask", "method", 2, 3, "c-test"),
        DefRow("src/app.py", "Flask", "", "class", 1, 6, "c-flask"),
        DefRow("src/app.py", "make_response", "Flask", "method", 2, 3, "c-flask"),
        DefRow("src/app.py", "dispatch", "Flask", "method", 5, 6, "c-flask"),
        DefRow("src/wrappers.py", "Response", "", "class", 40, 60, "c-response"),
    ]
    refs = [
        RefRow("src/app.py", "c-flask", "Response", "", 3),
        RefRow("src/app.py", "c-flask", "make_response", "self", 6),
        RefRow("tests/test_app.py", "c-test2", "dispatch", "app", 9),
    ]
    return SymbolTable(defs, refs, [("src/app.py", "Response", "wrappers", "Response")])


async def test_find_symbol_ranks_exact_code_definitions_first(tmp_path: Path) -> None:
    record = repo(tmp_path, "flask")
    symbols = symbols_fixture(Path(record.source))
    state = FakeState(FakeMetadata([record], as_indexed(record)), symbols)
    result = await Tools(engine_for(state, Path(record.source))).find_symbol(
        {"name": "Flask.make_response()", "limit": 2}, no_progress()
    )
    assert result.text.split("\n\n")[0] == (
        "### method Flask.make_response: src/app.py:2-3\n"
        "```python\n2      def make_response(self, rv):\n3          return Response(rv)\n```\n"
        "Called at: src/app.py:6 in Flask.dispatch\n"
        "Calls: Response (defined at src/wrappers.py:40)"
    )
    assert result.data is not None
    first = result.data["definitions"][0]
    assert first["callers"] == [{"file": "src/app.py", "line": 6, "in": "Flask.dispatch"}]
    assert first["callees"] == [
        {"name": "Response", "file": "src/wrappers.py", "line": 40, "call_line": 3}
    ]
    assert [(d["name"], d["file"]) for d in result.data["definitions"]] == [
        ("Flask.make_response", "src/app.py"),
        ("Flask.make_response", "tests/test_app.py"),
    ]
    assert "more definition" not in result.text  # the scoped lookup leaves helpers.py out
    one = await Tools(engine_for(state, Path(record.source))).find_symbol(
        {"name": "make_response", "limit": 1}, no_progress()
    )
    assert "\n\n2 more definitions with this name; raise `limit` to see them." in one.text


def test_call_sites_and_calls_are_per_definition_not_per_chunk(tmp_path: Path) -> None:
    table = symbols_fixture(tmp_path)
    make, dispatch = (d for d in table.defs_in("src/app.py") if d.name != "Flask")
    assert table.enclosing("src/app.py", 6) == dispatch
    assert table.enclosing("src/app.py", 4).name == "Flask"  # type: ignore[union-attr]
    assert table.enclosing("src/app.py", 99) is None
    # make_response and dispatch share a chunk; each still gets only its own calls.
    assert [(r.line, t.name) for r, t in table.calls_in(make)] == [(3, "Response")]
    assert [(r.line, t.name) for r, t in table.calls_in(dispatch)] == [(6, "make_response")]
    assert [(r.line, c.name if c else None) for r, c in table.call_sites(make)] == [(6, "dispatch")]
    # The only `dispatch` there is: a call outside any definition still counts.
    assert [(r.file, r.line, c) for r, c in table.call_sites(dispatch)] == [
        ("tests/test_app.py", 9, None)
    ]


def test_ranked_definitions_puts_the_exact_colon_name_first() -> None:
    from glowfin.mcp.tools import _ranked_definitions

    other = DefRow("lib/Mojo/Server/PSGI.pm", "run", "Mojo.Server.PSGI", "function", 1, 3, None)
    exact = DefRow(
        "lib/Mojolicious/Command/psgi.pm", "run", "Mojolicious.Command.psgi", "function", 1, 3, None
    )
    table = SymbolTable([other, exact], [], [])
    assert _ranked_definitions(table, "Mojolicious::Command::psgi::run") == [exact, other]


def test_ranked_definitions_looks_up_the_original_name_and_keeps_colon_types() -> None:
    from glowfin.mcp.tools import _ranked_definitions

    std_sort = DefRow("src/sort.cpp", "sort", "std", "function", 1, 3, None)
    other_sort = DefRow("src/util.py", "sort", "", "function", 1, 3, None)
    ruby_type = DefRow("lib/foo.rb", "Foo::Bar", "", "class", 1, 5, None)
    table = SymbolTable([std_sort, other_sort, ruby_type], [], [])
    # `std::sort` finds only the sort in `std`; a `::` type's own name is found whole.
    assert _ranked_definitions(table, "std::sort") == [std_sort]
    assert _ranked_definitions(table, "Foo::Bar") == [ruby_type]


async def test_find_symbol_suggests_similar_names(tmp_path: Path) -> None:
    record = repo(tmp_path, "flask")
    state = FakeState(FakeMetadata([record]), symbols_fixture(Path(record.source)))
    result = await Tools(engine_for(state, Path(record.source))).find_symbol(
        {"name": "make_resp"}, no_progress()
    )
    assert result.text == (
        "No definition named 'make_resp' in flask. Similar names: make_response, "
        "Flask.make_response."
    )
    assert not result.is_error


def section(start: int, body: str) -> IndexChunk:
    return IndexChunk(
        file_path="cart.py",
        symbol_name="",
        symbol_type="function",
        signature="",
        docstring="",
        body=body,
        start_line=start,
        end_line=start + body.count("\n"),
        language="python",
        token_count=8,
    )


def indexed_cart(
    tmp_path: Path, sections: list[IndexChunk], definition: DefRow
) -> tuple[Tools, Path]:
    """A repository whose index holds ``sections`` of ``cart.py``, which has changed since."""
    record = repo(tmp_path, "shop")
    (tmp_path / "data").mkdir()
    state = FakeState(
        FakeMetadata([record], [FileRecord(record.id, "cart.py", "python", 1, "old")]),
        SymbolTable([definition], [], []),
    )
    state.data_dir = tmp_path / "data"
    ChunkStore(record.id, state.data_dir).add(sections)
    return Tools(engine_for(state, Path(record.source))), Path(record.source) / "cart.py"


PRICE = "def price_of(item):\n    return item.price"
TAX = "def apply_tax(total):\n    return total * 1.2"


@pytest.mark.parametrize("now", [f"def new():\n    pass\n\n\n{PRICE}\n\n\n{TAX}\n", None])
async def test_find_symbol_shows_the_indexed_code_of_a_changed_file(
    tmp_path: Path, now: str | None
) -> None:
    definition = DefRow("cart.py", "apply_tax", "", "function", 5, 6, "c")
    tools, file = indexed_cart(tmp_path, [section(1, f"{PRICE}\n\n\n{TAX}")], definition)
    if now is not None:  # None: the file was deleted
        file.write_text(now)
    result = await tools.find_symbol({"name": "apply_tax"}, no_progress())
    assert "```python\n5  def apply_tax(total):\n6      return total * 1.2\n```" in result.text
    assert "price_of" not in result.text
    assert "Changed since it was indexed: cart.py" in result.text
    assert result.data is not None
    assert result.data["definitions"][0]["code"] == TAX


async def test_find_symbol_shows_no_code_when_the_index_has_none_for_those_lines(
    tmp_path: Path,
) -> None:
    definition = DefRow("cart.py", "apply_tax", "", "function", 5, 6, "c")
    tools, file = indexed_cart(tmp_path, [section(1, PRICE)], definition)
    file.write_text(f"{PRICE}\n\n\ndef other():\n    pass\n")
    result = await tools.find_symbol({"name": "apply_tax"}, no_progress())
    assert "The index has no text for these lines, so no code is shown." in result.text
    assert "def other" not in result.text and "```" not in result.text
    assert "lines)" not in result.text
    assert result.data is not None
    assert result.data["definitions"][0]["code"] == ""


async def test_find_symbol_keeps_line_numbers_when_the_index_skips_lines(tmp_path: Path) -> None:
    definition = DefRow("cart.py", "Cart", "", "class", 1, 5, "c")
    sections = [section(1, "class Cart:\n    size = 0"), section(4, "    def clear(self):")]
    tools, file = indexed_cart(tmp_path, sections, definition)
    file.write_text("changed\n")
    result = await tools.find_symbol({"name": "Cart"}, no_progress())
    assert "cart.py:1-5 (3 of 5 lines)" in result.text
    assert "1  class Cart:\n2      size = 0\n4      def clear(self):\n" in result.text


# --- answers ----------------------------------------------------------------------------------


def fake_answer(*events: tuple[str, dict[str, Any]]) -> Any:
    async def answer_events(*args: Any, **kwargs: Any) -> AsyncIterator[dict[str, str]]:
        for kind, data in events:
            yield {"event": kind, "data": json.dumps(data)}

    return answer_events


async def test_ask_returns_the_checked_answer_with_its_citations(
    code_repo: tuple[Engine, RepoRecord], monkeypatch: pytest.MonkeyPatch
) -> None:
    import glowfin.api.engine

    engine, _ = code_repo
    sentences = [{"text": "It reads lines.", "label": "verified"}]
    monkeypatch.setattr(
        glowfin.api.engine,
        "answer_events",
        fake_answer(
            ("status", {"message": "Searching"}),
            ("token", {"text": "It reads "}),
            ("token", {"text": "lines."}),
            ("citation", {"file": "pkg/mod.py", "start": 2, "end": 4, "symbol": "read"}),
            ("grounding", {"score": 0.9, "verdict": "high", "sentences": sentences}),
            ("notice", {"message": "Not shown: the caller."}),
            ("done", {"total_citations": 1}),
        ),
    )
    result = await Tools(engine).ask({"question": "How?", "path": "pkg/mod.py"}, no_progress())
    assert result.text == (
        "It reads lines.\n\n"
        "Checked: every sentence is supported by the lines it cites (grounding high).\n\n"
        "Cited code:\n- pkg/mod.py:2-4 (read)\n\n"
        "Note: Not shown: the caller."
    )
    assert result.data is not None and result.data["found"] is True


async def test_ask_not_found_is_an_answer_and_other_errors_are_tool_errors(
    code_repo: tuple[Engine, RepoRecord], monkeypatch: pytest.MonkeyPatch
) -> None:
    import glowfin.api.engine

    engine, _ = code_repo
    not_found = ("error", {"type": "not_found", "message": "Nothing about billing."})
    monkeypatch.setattr(glowfin.api.engine, "answer_events", fake_answer(not_found))
    result = await Tools(engine).ask({"question": "Billing?"}, no_progress())
    assert result.text == "Not found in proj: Nothing about billing." and not result.is_error
    failed = ("error", {"type": "llm_error", "message": "The LLM rate limit was hit."})
    monkeypatch.setattr(glowfin.api.engine, "answer_events", fake_answer(failed))
    with pytest.raises(ToolError, match="rate limit"):
        await Tools(engine).ask({"question": "Billing?"}, no_progress())


def test_verification_names_the_sentences_to_double_check() -> None:
    sentences = [
        {"text": "A is true.", "label": "verified"},
        {"text": "B is likely.", "label": "weak"},
        {"text": "C is made up.", "label": "unsupported"},
    ]
    assert mcp_tools._verification(None) == ""
    assert (
        mcp_tools._verification({"score": 0.42, "verdict": "medium"}) == "Grounding: 0.42 (medium)."
    )
    assert mcp_tools._verification({"verdict": "medium", "sentences": sentences}) == (
        "Checked: 1 of 3 sentences are supported by the lines they cite (grounding medium). "
        "Check these against the code before relying on them: B is likely. | C is made up."
    )


async def test_check_statement_reports_the_verdict_and_the_code(
    code_repo: tuple[Engine, RepoRecord], monkeypatch: pytest.MonkeyPatch
) -> None:
    import glowfin.api.engine

    engine, _ = code_repo
    finding = SimpleNamespace(
        status="contradicted",
        reason="The default is 10, not 30.",
        confidence="high",
        code_file="pkg/mod.py",
        code_start=4,
        code_end=4,
        code_symbol=None,
        code_excerpt="TIMEOUT = 10",
        suggestion="The default timeout is 10 seconds.",
    )

    async def check(state: Any, record: Any, statement: str) -> Any:
        return finding

    monkeypatch.setattr(glowfin.api.engine, "check_statement", check)
    result = await Tools(engine).check_statement(
        {"statement": "The default timeout is 30 seconds."}, no_progress()
    )
    assert result.text == (
        "Contradicted by the code.\n\nThe default is 10, not 30.\n\nCode: pkg/mod.py:4\n\n"
        "```python\nTIMEOUT = 10\n```\n\nSuggestion: The default timeout is 10 seconds."
    )
    assert result.data is not None and result.data["verdict"] == "contradicted"


async def test_locate_issue_reads_links_and_pasted_text(
    code_repo: tuple[Engine, RepoRecord], monkeypatch: pytest.MonkeyPatch
) -> None:
    import glowfin.explore.issues as issues

    engine, _ = code_repo
    seen: list[tuple[str, int]] = []

    async def locate(state: Any, record: Any, issue: Any, steps: int = 6) -> Any:
        seen.append((issue.title, steps))
        return issue

    def fetch(url: str) -> Any:
        if url.endswith("/404"):
            raise issues.IssueFetchError("Issue o/r#404 was not found.")
        return issues.Issue(title="From GitHub", body="", comments=[], url=url, number=1)

    monkeypatch.setattr(issues, "locate", locate)
    monkeypatch.setattr(issues, "fetch_issue", fetch)
    monkeypatch.setattr(issues, "issue_payload", lambda state, record, r: {"title": r.title})
    monkeypatch.setattr(issues, "issue_markdown", lambda data: "# " + data["title"])

    tools = Tools(engine)
    pasted = await tools.locate_issue({"issue": "Crash in send_file\n\nTrace..."}, no_progress())
    linked = await tools.locate_issue(
        {"issue": "https://github.com/o/r/issues/1", "limit": 3}, no_progress()
    )
    assert (pasted.text, linked.text) == ("# Crash in send_file", "# From GitHub")
    assert seen == [("Crash in send_file", 6), ("From GitHub", 3)]
    with pytest.raises(ToolError, match="was not found"):
        await tools.locate_issue({"issue": "https://github.com/o/r/issues/404"}, no_progress())


@pytest.mark.parametrize(
    "link",
    [
        "https://gitlab.com/a/b/-/issues/2",
        "  HTTP://example.com/bug/7\n",
        "https://github.com/o/r",
    ],
)
async def test_locate_issue_refuses_a_link_it_cannot_read(
    code_repo: tuple[Engine, RepoRecord], link: str
) -> None:
    engine, _ = code_repo
    with pytest.raises(ToolError, match="Only GitHub issue and pull request links can be read"):
        await Tools(engine).locate_issue({"issue": link}, no_progress())


@pytest.mark.parametrize(
    "text",
    [
        "https://gitlab.com/a/b/-/issues/2 crashes send_file",
        "Crash in send_file\nhttps://gitlab.com/a/b/-/issues/2",
        "https://github.com/o/r/pull/3",
    ],
)
async def test_locate_issue_still_reads_text_with_links_and_pull_requests(
    code_repo: tuple[Engine, RepoRecord], monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    import glowfin.explore.issues as issues

    async def locate(state: Any, record: Any, issue: Any, steps: int = 6) -> Any:
        return issue

    found = issues.Issue(title="Fetched", body="", comments=[], url=text, number=3)
    monkeypatch.setattr(issues, "locate", locate)
    monkeypatch.setattr(issues, "fetch_issue", lambda url: found)
    monkeypatch.setattr(issues, "issue_payload", lambda state, record, r: {"title": r.title})
    monkeypatch.setattr(issues, "issue_markdown", lambda data: data["title"])

    engine, _ = code_repo
    result = await Tools(engine).locate_issue({"issue": text}, no_progress())
    assert result.text


# --- searching code ---------------------------------------------------------------------------


def numbered_chunks() -> list[IndexChunk]:
    return [
        IndexChunk(
            file_path=f"f{n}.py",
            symbol_name=f"f{n}",
            symbol_type="function",
            signature=f"def f{n}()",
            docstring="",
            body=f"def f{n}(): pass",
            start_line=1,
            end_line=1,
            language="python",
            token_count=4,
        )
        for n in range(30)
    ]


def searching_tools(tmp_path: Path, chunks: list[IndexChunk]) -> Tools:
    """Tools whose search finds ``chunks``, ranked in the order given."""

    class Retriever:
        symbols = None

        async def retrieve(self, query: str, **kwargs: Any) -> list[IndexChunk]:
            return chunks

    state = FakeState(FakeMetadata([repo(tmp_path, "alpha")]))
    state.config = SimpleNamespace(index=IndexConfig(), retrieval=RetrievalConfig())
    state.glossary = lambda repo_id: None  # type: ignore[attr-defined]
    state.build_retriever = lambda *a, **k: Retriever()  # type: ignore[attr-defined]
    state.reranker = SimpleNamespace(  # type: ignore[attr-defined]
        rerank_with_scores=lambda query, pool, top: [(c, 0.0) for c in pool[:top]]
    )
    state.precise_reranker = None  # type: ignore[attr-defined]
    return Tools(engine_for(state, tmp_path / "alpha"))


@pytest.mark.parametrize(("limit", "expected"), [(None, 8), (3, 3), (20, 20)])
async def test_search_code_returns_as_many_results_as_the_limit(
    tmp_path: Path, limit: int | None, expected: int
) -> None:
    tools = searching_tools(tmp_path, numbered_chunks())
    args: dict[str, Any] = {"query": "what f does"}
    if limit is not None:
        args["limit"] = limit
    result = await tools.search_code(args, no_progress())
    assert result.data is not None
    assert len(result.data["results"]) == expected


@pytest.mark.parametrize("limit", [8, 20])
async def test_search_code_keeps_the_quoted_text_near_the_top(tmp_path: Path, limit: int) -> None:
    chunks = numbered_chunks()
    chunks[18].body = 'def f18(): raise ValueError("no such blueprint")'
    tools = searching_tools(tmp_path, chunks)

    result = await tools.search_code(
        {"query": 'where is "no such blueprint" raised', "limit": limit}, no_progress()
    )

    assert result.data is not None
    files = [r["file"] for r in result.data["results"]]
    assert files[:3] == ["f0.py", "f18.py", "f1.py"]
    assert files.count("f18.py") == 1
    assert len(files) == limit


# --- drift ------------------------------------------------------------------------------------


def finding(doc_line: int, status: str, confidence: str, **extra: Any) -> dict[str, Any]:
    return {
        "fingerprint": f"fp{doc_line}",
        "doc_file": "README.md",
        "doc_line": doc_line,
        "status": status,
        "confidence": confidence,
        "claim": f"claim {doc_line}",
        "reason": f"reason {doc_line}",
        **extra,
    }


async def test_drift_report_shows_open_problems_at_the_asked_confidence(tmp_path: Path) -> None:
    report = {
        "findings": [
            finding(30, "stale", "medium", suggestion="`--color`"),
            finding(10, "contradicted", "high", code_file="a.py", code_start=3, code_end=5),
            finding(20, "stale", "low"),
            finding(40, "supported", "high"),
            finding(50, "contradicted", "high", suppressed=True),
        ],
        "counts": {"contradicted": 2, "stale": 2, "supported": 1},
    }
    record = repo(tmp_path, "proj")
    metadata = FakeMetadata([record], report=report, report_time="2026-12-01T10:00:00")
    tools = Tools(engine_for(FakeState(metadata), Path(record.source)))
    result = await tools.drift_report({}, no_progress())
    assert result.text.splitlines() == [
        "Documentation drift in proj (the report from 2026-12-01T10:00:00): 2 problems at medium "
        "confidence or above. All findings: 2 contradicted, 2 naming what no longer exists, "
        "1 supported.",
        "- [high] README.md:10: reason 10 Code: a.py:3-5.",
        "- [medium] README.md:30: reason 30 Suggested: `--color`.",
    ]
    low = await tools.drift_report({"min_confidence": "low", "limit": 1}, no_progress())
    assert low.text.splitlines()[-1] == "... and 2 more; raise `limit` to see them."
    assert low.data is not None and low.data["total"] == 3
    assert set(low.data["findings"][0]) >= {"fingerprint", "doc_file", "doc_line", "status"}


# --- the tool list ----------------------------------------------------------------------------


def test_every_tool_has_a_consistent_schema(tmp_path: Path) -> None:
    tools = build(Engine(None, tmp_path))
    assert [t.name for t in tools] == [
        "search_code",
        "find_symbol",
        "read_code",
        "ask",
        "check_statement",
        "locate_issue",
        "drift_report",
        "list_repositories",
        "index_repository",
    ]
    for tool in tools:
        schema = tool.input_schema
        assert schema["type"] == "object" and schema["additionalProperties"] is False
        assert set(schema.get("required", [])) <= set(schema["properties"]), tool.name
        defaults = {k: v["default"] for k, v in schema["properties"].items() if "default" in v}
        required = {k: "x" for k in schema.get("required", [])}
        assert invalid_arguments({**required, **defaults}, schema) is None, tool.name
        assert tool.description and tool.title and len(tool.description) < 500
    outside = {t.name for t in tools if t.open_world}  # an LLM or GitHub
    assert outside == {"ask", "check_statement", "locate_issue", "drift_report", "index_repository"}
    assert [t.name for t in tools if not t.read_only] == ["index_repository"]


async def test_ask_displays_marked_paths_in_text_and_data(
    code_repo: tuple[Engine, RepoRecord], monkeypatch: pytest.MonkeyPatch
) -> None:
    import glowfin.api.engine

    engine, _ = code_repo
    monkeypatch.setattr(
        glowfin.api.engine,
        "answer_events",
        fake_answer(("token", {"text": "See [docs/a%20b::1]."})),
    )
    result = await Tools(engine).ask({"question": "How?"}, no_progress())
    assert result.text.startswith("See [docs/a b:1].")
    assert result.data is not None and result.data["answer"] == "See [docs/a b:1]."


async def test_read_code_counts_form_feeds_as_part_of_the_line(
    code_repo: tuple[Engine, RepoRecord],
) -> None:
    engine, record = code_repo
    (Path(record.source) / "pkg" / "feed.py").write_text(
        "line one\x0cstill one\nline two\n", encoding="utf-8"
    )
    result = await Tools(engine).read_code({"path": "pkg/feed.py"}, no_progress())
    assert result.text.startswith("pkg/feed.py, lines 1-2 of 2:")
    assert "1  line one\x0cstill one" in result.text


async def test_find_symbol_reads_lines_with_form_feeds_at_their_number(tmp_path: Path) -> None:
    record = repo(tmp_path, "feed")
    root = Path(record.source)
    (root / "src").mkdir()
    (root / "src" / "feed.py").write_text(
        "x = 1\x0cstill line one\ndef run():\n    return 2\n", encoding="utf-8"
    )
    defs = [DefRow("src/feed.py", "run", "", "function", 2, 3, "c-run")]
    state = FakeState(FakeMetadata([record], as_indexed(record)), SymbolTable(defs, [], []))
    result = await Tools(engine_for(state, root)).find_symbol(
        {"name": "run", "limit": 1}, no_progress()
    )
    assert result.data is not None
    assert result.data["definitions"][0]["code"] == "def run():\n    return 2"
