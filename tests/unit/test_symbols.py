"""Unit tests for the symbol table: call resolution, neighbours, file graph and repo map."""

from __future__ import annotations

import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from glowfin.explore.diagrams import AmbiguousTargetError, find_definition
from glowfin.ingestion.chunker import SemanticChunker
from glowfin.ingestion.documents import parse_document
from glowfin.ingestion.parser import TreeSitterParser
from glowfin.retrieval.repomap import build_repo_map, pagerank
from glowfin.storage.pipeline import file_symbols
from glowfin.storage.symbols import DefRow, RefRow, SymbolStore, SymbolTable, first_overloads

FILES = {
    "pkg/store.py": (
        "class Store:\n"
        "    def get(self, key):\n"
        "        return self._read(key)\n"
        "\n"
        "    def _read(self, key):\n"
        "        return key\n"
    ),
    "pkg/service.py": (
        "from pkg.store import Store\n"
        "from .util import helper\n"
        "\n"
        "def serve(key):\n"
        "    store = Store()\n"
        "    helper(key)\n"
        "    return store.get(key)\n"
    ),
    "pkg/util.py": "def helper(x):\n    return x\n\ndef get(x):\n    return x\n",
    "web/api.ts": (
        "import { fetchJson } from './http.js';\nexport const load = () => fetchJson('/a');\n"
    ),
    "web/http.ts": "export function fetchJson(url: string) {\n  return fetch(url);\n}\n",
    # `serve` here is a method of some object, not the Python function of that name.
    "web/view.ts": "export const show = (app: any) => app.serve('/');\n",
}


def _table(tmp_path: Path) -> SymbolTable:
    parser, chunker = TreeSitterParser(), SemanticChunker(merge_tokens=0, min_tokens=1)
    store = SymbolStore("repo", tmp_path)
    facts = []
    for path, source in FILES.items():
        language = "typescript" if path.endswith(".ts") else "python"
        parsed = parser.parse_file(path, source, language)
        facts.append(file_symbols(parsed, chunker.chunk_file(parsed)))
    store.replace_files(facts)
    return store.load()


def _ref(table: SymbolTable, file: str, name: str) -> object:
    return next(r for r in table.refs if r.file == file and r.name == name)


def test_lua_and_rake_calls_stay_in_their_language() -> None:
    defs = [
        DefRow("tool.py", "publish", "", "function", 1, 2, "p"),
        DefRow("tasks.rb", "release", "", "function", 1, 2, "r"),
    ]
    lua = RefRow("init.lua", "l", "publish", "", 1)
    rake = RefRow("build.rake", "k", "release", "", 1)
    table = SymbolTable(defs, [lua, rake], [])
    assert table.resolve(lua) is None
    assert table.resolve(rake) == defs[1]


def test_calls_resolve_through_imports_and_the_same_file(tmp_path: Path) -> None:
    table = _table(tmp_path)
    assert table.resolve(_ref(table, "pkg/service.py", "Store")).file == "pkg/store.py"  # type: ignore[arg-type,union-attr]
    assert table.resolve(_ref(table, "pkg/service.py", "helper")).file == "pkg/util.py"  # type: ignore[arg-type,union-attr]
    read = table.resolve(_ref(table, "pkg/store.py", "_read"))  # type: ignore[arg-type]
    assert read is not None and read.parent == "Store"
    # A relative TS import naming the compiled .js file resolves to the .ts source.
    assert table.resolve(_ref(table, "web/api.ts", "fetchJson")).file == "web/http.ts"  # type: ignore[arg-type,union-attr]


def test_a_name_defined_twice_resolves_on_an_object_named_after_its_type(tmp_path: Path) -> None:
    table = _table(tmp_path)
    # `get` is defined twice (Store.get and util.get); `store = Store()` names its type.
    target = table.resolve(_ref(table, "pkg/service.py", "get"))  # type: ignore[arg-type]
    assert target is not None and target.qualified_name == "Store.get"


def test_calls_never_resolve_into_another_language(tmp_path: Path) -> None:
    table = _table(tmp_path)
    assert table.resolve(_ref(table, "web/view.ts", "serve")) is None  # type: ignore[arg-type]
    assert ("web/view.ts", "pkg/service.py") not in table.file_edges()


def test_objective_c_calls_only_resolve_to_objective_c_definitions() -> None:
    table = SymbolTable(
        [
            _d("Worker.m", "doThing:", "method", "Worker"),
            _d("legacy.c", "doThing:", "function"),
        ],
        [
            _r("Caller.m", "doThing:", "worker"),
            _r("caller.c", "doThing:"),
        ],
        [],
    )

    assert _resolved(table, table.refs[0]) == "Worker.m:Worker.doThing:"
    assert _resolved(table, table.refs[1]) == "legacy.c:doThing:"


def test_objective_c_calls_c_functions_and_selector_lookup_uses_first_part() -> None:
    table = SymbolTable(
        [
            _d("Worker.m", "doThing:withCount:", "method", "Worker"),
            _d("helpers.c", "make_worker"),
        ],
        [_r("Caller.m", "make_worker")],
        [],
    )

    assert _resolved(table, table.refs[0]) == "helpers.c:make_worker"
    assert [d.qualified_name for d in table.lookup("doThing")] == ["Worker.doThing:withCount:"]


def test_objective_c_receiver_does_not_resolve_to_a_c_function() -> None:
    table = SymbolTable(
        [_d("tasks.c", "resume")],
        [_r("Caller.m", "resume", "task")],
        [],
    )

    assert table.resolve(table.refs[0]) is None


def test_objective_c_builtins_do_not_change_other_languages() -> None:
    table = SymbolTable(
        [_d("worker.py", "init", "method", "Worker")],
        [_r("caller.py", "init", "x")],
        [],
    )

    assert _resolved(table, table.refs[0]) == "worker.py:Worker.init"


def test_objective_c_framework_and_class_messages_do_not_resolve_to_repo_methods() -> None:
    table = SymbolTable(
        [
            _d("CustomArray.m", "addObject:", "method", "CustomArray"),
            _d("Session.m", "sharedSession", "method", "Session"),
            _d("Inspectable.m", "isKindOfClass:", "method", "Inspectable"),
            _d("Worker.m", "performWork", "method", "Worker"),
        ],
        [
            _r("Caller.m", "addObject:", "a"),
            _r("Caller.m", "sharedSession", "NSURLSession"),
            _r("Caller.m", "isKindOfClass:", "value"),
            _r("Caller.m", "performWork", "OtherWorker"),
            _r("Caller.m", "performWork", "Worker"),
        ],
        [],
    )

    calls = {(ref.qualifier, ref.name): _resolved(table, ref) for ref in table.refs}
    assert calls[("a", "addObject:")] is None
    assert calls[("NSURLSession", "sharedSession")] is None
    assert calls[("value", "isKindOfClass:")] is None
    assert calls[("OtherWorker", "performWork")] is None
    assert calls[("Worker", "performWork")] == "Worker.m:Worker.performWork"


def test_objective_c_calls_prefer_implementations_over_interface_declarations(
    tmp_path: Path,
) -> None:
    source = """\
@interface Worker ()
- (void)performWork;
@end

@implementation Worker
- (void)performWork {}
@end

void callWorker(Worker *worker) {
    [worker performWork];
}
"""
    parser, chunker = TreeSitterParser(), SemanticChunker(merge_tokens=0, min_tokens=1)
    parsed = parser.parse_file("Worker.m", source, "objc")
    store = SymbolStore("repo", tmp_path)
    store.replace_files([file_symbols(parsed, chunker.chunk_file(parsed))])
    table = store.load()
    ref = next(ref for ref in table.refs if ref.name == "performWork")

    target = table.resolve(ref)
    assert target is not None
    assert target.start == 6
    assert not target.signature.endswith(";")


def test_a_definition_with_a_long_doc_comment_is_linked_to_its_code(tmp_path: Path) -> None:
    docs = "".join(f"/// Line {i} explains one more thing about retries.\n" for i in range(60))
    source = f"{docs}#[inline]\npub fn retry() {{\n    wait();\n}}\n\nfn wait() {{}}\n"
    parsed = TreeSitterParser().parse_file("a.rs", source, "rust")
    chunks = SemanticChunker(max_tokens=200, merge_tokens=0, min_tokens=1).chunk_file(parsed)
    store = SymbolStore("repo", tmp_path)
    store.replace_files([file_symbols(parsed, chunks)])
    table = store.load()

    retry = next(d for d in table.defs if d.name == "retry")
    chunk = next(c for c in chunks if c.chunk_id == retry.chunk_id)
    assert "pub fn retry()" in chunk.body and chunk.start_line > 1
    assert (retry.start, retry.end) == (1, 64)  # its lines still include the comment
    (call,) = table.refs_by_chunk[retry.chunk_id]
    assert call.name == "wait"


def test_objective_c_multiline_declarations_and_classes_prefer_implementations(
    tmp_path: Path,
) -> None:
    source = """\
@interface Worker
- (void)performWork:(id)value
             count:(int)count;
@end

@implementation Worker
- (void)performWork:(id)value count:(int)count {}
@end

void callWorker(Worker *worker) {
    [worker performWork:nil count:1];
}
"""
    parser, chunker = TreeSitterParser(), SemanticChunker(merge_tokens=0, min_tokens=1)
    parsed = parser.parse_file("Worker.m", source, "objc")
    store = SymbolStore("repo", tmp_path)
    store.replace_files([file_symbols(parsed, chunker.chunk_file(parsed))])
    table = store.load()
    ref = next(ref for ref in table.refs if ref.name == "performWork:count:")

    target = table.resolve(ref)
    assert target is not None and target.start == 7
    classes = first_overloads([d for d in table.defs if d.name == "Worker"])
    assert len(classes) == 1 and classes[0].start == 6


def test_callers_and_callees(tmp_path: Path) -> None:
    table = _table(tmp_path)
    serve = next(d for d in table.defs if d.name == "serve")
    helper = next(d for d in table.defs if d.name == "helper")
    assert helper.chunk_id in table.callees(serve.chunk_id)  # type: ignore[arg-type]
    assert serve.chunk_id in table.callers(helper.chunk_id)  # type: ignore[arg-type]


def test_lookup_ignores_case_and_underscores(tmp_path: Path) -> None:
    table = _table(tmp_path)
    assert [d.file for d in table.lookup("fetch_json")] == ["web/http.ts"]
    assert [d.qualified_name for d in table.lookup("Store.get")] == ["Store.get"]


def test_store_replaces_and_deletes_per_file(tmp_path: Path) -> None:
    _table(tmp_path)
    store = SymbolStore("repo", tmp_path)
    store.delete_files(["pkg/util.py"])
    table = store.load()
    assert not table.lookup("helper")
    assert table.lookup("serve")


def test_ocaml_legacy_store_migrates_and_replaces_metadata(tmp_path: Path) -> None:
    store = SymbolStore("legacy", tmp_path)
    with sqlite3.connect(store.db_path) as conn:
        conn.execute("DROP TABLE refs")
        conn.execute(
            "CREATE TABLE refs (file TEXT, chunk_id TEXT, name TEXT, qualifier TEXT, line INTEGER)"
        )
        conn.execute("INSERT INTO defs VALUES ('a.ml', 'run', '', 'function', 1, 1, NULL, '')")
        conn.execute("INSERT INTO refs VALUES ('a.ml', NULL, 'run', '', 2)")
    store = SymbolStore("legacy", tmp_path)
    table = store.load()
    assert table.resolve(table.refs[0]) == table.defs[0]

    parser, chunker = TreeSitterParser(), SemanticChunker(merge_tokens=0, min_tokens=1)
    parsed = parser.parse_file("a.ml", "let f x = run x\nlet run x = x\n", "ocaml")
    store.replace_files([file_symbols(parsed, chunker.chunk_file(parsed))])
    table = store.load()
    assert table.resolve(table.refs[0]) is None
    store.delete_files(["a.ml"])
    assert not store.load().refs


def test_current_store_opens_while_writer_holds_reserved_lock(tmp_path: Path, monkeypatch) -> None:
    store = SymbolStore("reader", tmp_path)
    connect = sqlite3.connect
    with connect(store.db_path) as writer:
        writer.execute("INSERT INTO refs VALUES ('a.ml', NULL, 'run', '', 2, 7)")
    with connect(store.db_path) as writer:
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("UPDATE refs SET offset = 9")
        with monkeypatch.context() as patch:
            patch.setattr(sqlite3, "connect", lambda *a, **kw: connect(*a, timeout=0.01, **kw))
            refs = SymbolStore("reader", tmp_path).load().refs
        assert [(ref.file, ref.name, ref.offset) for ref in refs] == [("a.ml", "run", 7)]


def test_concurrent_legacy_store_migration(tmp_path: Path, monkeypatch) -> None:
    store = SymbolStore("race", tmp_path)
    connect = sqlite3.connect
    with connect(store.db_path) as conn:
        conn.execute("DROP TABLE refs")
        conn.execute(
            "CREATE TABLE refs (file TEXT, chunk_id TEXT, name TEXT, qualifier TEXT, line INTEGER)"
        )
        conn.execute("INSERT INTO refs VALUES ('a.ml', NULL, 'run', '', 2)")

    initial_checks = threading.Barrier(2)
    checks: dict[int, list[bool]] = {}

    class CoordinatedConnection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            result = super().execute(sql, *args, **kwargs)
            if sql == "PRAGMA table_info(refs)":
                rows = result.fetchall()
                thread_checks = checks.setdefault(threading.get_ident(), [])
                thread_checks.append(any(row[1] == "offset" for row in rows))
                if len(thread_checks) == 1:
                    initial_checks.wait(timeout=5)
                return rows
            return result

    with monkeypatch.context() as patch:
        patch.setattr(
            sqlite3, "connect", lambda *a, **kw: connect(*a, factory=CoordinatedConnection, **kw)
        )
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(SymbolStore, "race", tmp_path)
            second = pool.submit(SymbolStore, "race", tmp_path)
            first.result(timeout=10)
            second.result(timeout=10)

    assert sorted(checks.values()) == [[False, False], [False, True]]
    with connect(store.db_path) as conn:
        assert conn.execute("SELECT * FROM refs").fetchall() == [("a.ml", None, "run", "", 2, -1)]
    assert len(SymbolStore("race", tmp_path).load().refs) == 1


def test_repo_map_ranks_files_others_depend_on(tmp_path: Path) -> None:
    table = _table(tmp_path)
    repo_map = build_repo_map(table, sorted(FILES))
    ranked = [f.path for f in repo_map.files]
    assert ranked.index("pkg/store.py") < ranked.index("pkg/service.py")
    text = repo_map.render(max_tokens=200)
    assert "pkg/store.py" in text and "class Store" in text


def test_pagerank_sums_to_one_and_favours_the_target() -> None:
    from collections import Counter

    scores = pagerank(["a", "b", "c"], Counter({("a", "c"): 1, ("b", "c"): 1}))
    assert abs(scores.sum() - 1.0) < 1e-6
    assert scores[2] > scores[0]


def _d(file: str, name: str, kind: str = "function", parent: str = "") -> DefRow:
    return DefRow(file, name, parent, kind, 1, 2, None)


def _r(file: str, name: str, qualifier: str = "") -> RefRow:
    return RefRow(file, None, name, qualifier, 1)


def _resolved(table: SymbolTable, ref: RefRow) -> str | None:
    target = table.resolve(ref)
    return f"{target.file}:{target.qualified_name}" if target else None


def test_go_builtins_and_other_modules_are_not_this_repositorys_code() -> None:
    table = SymbolTable(
        [
            _d("tsdb/head.go", "len", "method"),
            _d("tsdb/series.go", "newSeries"),
            _d("model/labels/labels.go", "FromMap"),
            _d("util/strutil/quote.go", "Quote"),
            _d("model/duration.go", "Duration", "type"),
        ],
        [
            _r("tsdb/db.go", "len"),
            _r("tsdb/db.go", "newSeries"),
            _r("tsdb/db.go", "FromMap", "labels"),
            _r("tsdb/db.go", "Quote", "strutil"),
            _r("tsdb/db.go", "Duration", "time"),
            _r("tsdb/db.go", "Duration", "model"),
        ],
        [
            ("tsdb/db.go", "labels", "github.com/org/repo/model/labels", ""),
            ("tsdb/db.go", "strutil", "github.com/org/repo/util/strutil", ""),
            ("tsdb/db.go", "time", "time", ""),
            ("tsdb/db.go", "model", "github.com/other/common/model", ""),
        ],
    )
    calls = {(r.qualifier, r.name): _resolved(table, r) for r in table.refs}
    assert calls[("", "len")] is None  # the builtin, not `func (h *Head) len()`
    assert calls[("", "newSeries")] == "tsdb/series.go:newSeries"  # same package
    assert calls[("labels", "FromMap")] == "model/labels/labels.go:FromMap"
    assert calls[("strutil", "Quote")] == "util/strutil/quote.go:Quote"
    assert calls[("time", "Duration")] is None  # the standard library
    assert calls[("model", "Duration")] is None  # another module, despite the `model` folder


def test_a_go_package_folder_whose_name_repeats_is_found_by_the_module_path() -> None:
    # Prometheus: `rules/` and `cmd/promtool/testdata/rules/` (and more) end in `rules`.
    table = SymbolTable(
        [
            _d("rules/manager.go", "NewManager"),
            _d("notifier/manager.go", "NewManager"),
            _d("cmd/promtool/testdata/rules/gen.go", "helper"),
            _d("web/api/rules/list.go", "list"),
        ],
        [
            _r("cmd/prometheus/main.go", "NewManager", "rules"),
            _r("cmd/prometheus/main.go", "NewManager", "notifier"),
        ],
        [
            ("cmd/prometheus/main.go", "rules", "github.com/org/repo/rules", ""),
            ("cmd/prometheus/main.go", "notifier", "github.com/org/repo/notifier", ""),
            ("web/web.go", "api", "github.com/org/repo/web/api/rules", ""),
        ],
    )
    calls = {r.qualifier: _resolved(table, r) for r in table.refs}
    assert calls == {
        "rules": "rules/manager.go:NewManager",
        "notifier": "notifier/manager.go:NewManager",
    }


def test_go_method_calls_stay_within_the_packages_a_package_imports() -> None:
    imports = [
        # `env` is declared in suite_test.go, which imports envtest; the test file doesn't.
        ("ctl/suite_test.go", "envtest", "github.com/org/repo/internal/envtest", ""),
        ("ctl/a.go", "helpers", "github.com/org/repo/helpers", ""),
    ]
    table = SymbolTable(
        [
            _d("internal/envtest/env.go", "Cleanup", "method", "Environment"),
            _d("cache/inmemory.go", "Flush", "method", "InMemoryCache"),
            _d("promql/value.go", "Result", "type"),
            _d("helpers/h.go", "Helper"),
            _d("ctl/a.go", "Run"),
        ],
        [
            _r("ctl/ctl_test.go", "Cleanup", "env"),
            _r("ctl/ctl_test.go", "Cleanup", "t"),
            _r("ctl/a.go", "Flush", "w"),
            _r("ctl/a.go", "Result", "recorder"),
        ],
        imports,
    )
    calls = {(r.qualifier, r.name): _resolved(table, r) for r in table.refs}
    assert calls == {
        ("env", "Cleanup"): "internal/envtest/env.go:Environment.Cleanup",
        ("t", "Cleanup"): None,  # testing.T's
        ("w", "Flush"): None,  # the package doesn't import cache: another library's Flush
        ("recorder", "Result"): None,  # `x.Result()` is a method call, never a type
    }


def test_a_go_modules_root_package_is_its_root_folder() -> None:
    table = SymbolTable(
        [_d("command.go", "Execute"), _d("doc/md.go", "GenMarkdown")],
        [_r("doc/md_test.go", "Execute", "cobra"), _r("cmd/x/main.go", "GenMarkdown", "doc")],
        [
            ("doc/md_test.go", "cobra", "github.com/org/cobra", ""),
            ("cmd/x/main.go", "doc", "github.com/org/cobra/doc", ""),
            ("cmd/x/main.go", "x", "github.com/org/cobra/cmd/x", ""),
        ],
    )
    assert table.module_files("github.com/org/cobra", "doc/md_test.go") == ["command.go"]
    calls = {r.qualifier: _resolved(table, r) for r in table.refs}
    assert calls == {"cobra": "command.go:Execute", "doc": "doc/md.go:GenMarkdown"}


def test_the_languages_own_globals_and_std_methods_are_not_repository_code() -> None:
    table = SymbolTable(
        [
            _d("src/plugin.ts", "parse", "method", "PluginContext"),
            _d("src/Json.java", "exit", "method", "Runner"),
            _d("src/haystack.rs", "is_file", "method", "Haystack"),
            _d("src/haystack.rs", "as_deref", "method", "Username"),
        ],
        [
            _r("src/fetch.ts", "parse", "JSON"),
            _r("src/Main.java", "exit", "System"),
            _r("src/walk.rs", "is_file", "path"),
            _r("src/walk.rs", "as_deref", "self.subdirectory"),
            _r("src/haystack.rs", "is_file", "haystack"),
        ],
        [],
    )
    calls = {(r.file, r.qualifier): _resolved(table, r) for r in table.refs}
    assert calls == {
        ("src/fetch.ts", "JSON"): None,
        ("src/Main.java", "System"): None,
        ("src/walk.rs", "path"): None,
        ("src/walk.rs", "self.subdirectory"): None,
        ("src/haystack.rs", "haystack"): "src/haystack.rs:Haystack.is_file",  # named after it
    }


def test_calls_on_the_methods_own_receiver_follow_its_type() -> None:
    def method(file: str, name: str, parent: str, start: int, end: int, signature: str) -> DefRow:
        return DefRow(file, name, parent, "method", start, end, None, signature)

    def call(file: str, name: str, qualifier: str, line: int) -> RefRow:
        return RefRow(file, None, name, qualifier, line)

    table = SymbolTable(
        [
            method("tsdb/db.go", "run", "DB", 10, 30, "func (db *DB) run(ctx context.Context)"),
            method(
                "tsdb/db.go", "Compact", "DB", 40, 60, "func (db *DB) Compact(ctx context.Context)"
            ),
            method(
                "tsdb/compact.go",
                "Compact",
                "LeveledCompactor",
                5,
                20,
                "func (c *LeveledCompactor) Compact()",
            ),
            method("tsdb/db.go", "reload", "DB", 70, 90, "func (db *DB) reload() error"),
            method("tsdb/head.go", "reload", "Head", 5, 9, "func (h *Head) reload() error"),
            method("tsdb/blocks.go", "Close", "DB", 5, 9, "func (db *DB) Close() error"),
            method("tsdb/head.go", "Close", "Head", 10, 19, "func (h *Head) Close() error"),
            method("app.py", "dumps", "JSONProvider", 1, 5, "def dumps(self, obj)"),
            method("app.py", "response", "JSONProvider", 6, 9, "def response(self, obj)"),
            method("app.py", "dumps", "DefaultProvider", 10, 14, "def dumps(self, obj)"),
        ],
        [
            call("tsdb/db.go", "Compact", "db", 20),  # inside DB.run
            call("tsdb/db.go", "reload", "db", 45),  # inside DB.Compact, defined in this file
            call("tsdb/db.go", "Close", "db", 50),  # DB.Close lives in another file of the package
            call("tsdb/db.go", "Close", "h", 55),  # some other object
            call("tsdb/db.go", "Compact", "c", 100),  # outside any method: some variable
            call("app.py", "dumps", "self", 7),  # inside JSONProvider.response
            call("app.py", "dumps", "super", 12),  # the base class's, not this one's
        ],
        [],
    )
    calls = [_resolved(table, r) for r in table.refs]
    assert calls == [
        "tsdb/db.go:DB.Compact",
        "tsdb/db.go:DB.reload",
        "tsdb/blocks.go:DB.Close",
        None,
        None,
        "app.py:JSONProvider.dumps",
        None,
    ]


def test_overloads_objects_named_after_their_type_and_types_reached_through_a_path() -> None:
    gson = "src/main/java/com/ex/Gson.java"
    adapter = "src/main/java/com/ex/TypeAdapter.java"
    test = "src/test/java/com/ex/GsonTest.java"
    errors, searcher = "crates/regex/src/error.rs", "crates/searcher/src/searcher/mod.rs"
    table = SymbolTable(
        [
            DefRow(gson, "toJson", "Gson", "method", 10, 12, None),
            DefRow(gson, "toJson", "Gson", "method", 14, 16, None),  # an overload
            DefRow(adapter, "toJson", "TypeAdapter", "method", 5, 7, None),
            DefRow(adapter, "toJson", "TypeAdapter", "method", 9, 11, None),
            DefRow(errors, "new", "Error", "method", 3, 5, None),
            DefRow(searcher, "new", "Encoding", "method", 3, 5, None),
            DefRow("flask/app.py", "url_for", "Flask", "method", 1, 3, None),
            DefRow("flask/helpers.py", "url_for", "", "function", 1, 3, None),
            DefRow("testdata/containers.json", "Command", "", "config", 9, 9, None),
        ],
        [
            RefRow(gson, None, "toJson", "", 11),  # one overload calling another
            RefRow(test, None, "toJson", "gson", 5),
            RefRow(test, None, "toJson", "typeAdapter", 6),
            RefRow(test, None, "toJson", "adapter", 7),  # not exactly a type's name
            RefRow("crates/core/flags/defs.rs", None, "new", "grep.searcher.Encoding", 3),
            RefRow("crates/core/search.rs", None, "new", "io.Error", 3),  # the standard library
            RefRow("tests/test_basic.py", None, "url_for", "flask", 3),  # the module's function
            RefRow("cmd/main.go", None, "Command", "app", 5),  # a JSON key is never called
        ],
        [("tests/test_basic.py", "flask", "flask", "")],
    )
    calls = [
        (f"{t.file}:{t.qualified_name}:{t.start}" if (t := table.resolve(r)) else None)
        for r in table.refs
    ]
    assert calls == [
        f"{gson}:Gson.toJson:10",
        f"{gson}:Gson.toJson:10",
        f"{adapter}:TypeAdapter.toJson:5",
        None,
        f"{searcher}:Encoding.new:3",
        None,
        None,
        None,
    ]


def test_standard_type_methods_and_literals_are_not_linked_to_a_lone_definition() -> None:
    writer = "src/com/ex/internal/Streams.java"
    table = SymbolTable(
        [
            _d(writer, "length", "method", "Streams.CurrentWrite"),
            _d("src/com/ex/Builder.java", "registerAdapter", "method", "Builder"),
            _d("src/com/ex/Json.java", "Json", "class"),
            _d("src/com/ex/JsonArray.java", "asList", "method", "JsonArray"),
            _d("src/com/ex/common/TestTypes.java", "Bag", "class", "TestTypes"),
        ],
        [
            _r("src/com/ex/Util.java", "length", "value"),
            _r("src/com/ex/Util.java", "length", "currentWrite"),
            _r("src/com/ex/Util.java", "length", '"yyyy"'),
            _r("src/com/ex/Util.java", "registerAdapter", "newBuilder()"),
            _r("src/com/ex/Util.java", "Json"),
            _r("src/com/ex/Util.java", "asList", "Arrays"),
            _r("src/com/ex/Util.java", "Bag"),
        ],
        [
            ("src/com/ex/Util.java", "Json", "com.ex", "Json"),
            ("src/com/ex/Util.java", "Arrays", "java.util", "Arrays"),
            ("src/com/ex/Util.java", "Bag", "com.ex.common.TestTypes", "Bag"),
        ],
    )
    calls = {(r.qualifier, r.name): _resolved(table, r) for r in table.refs}
    assert calls[("value", "length")] is None  # a String's
    assert calls[("currentWrite", "length")] == f"{writer}:Streams.CurrentWrite.length"
    assert calls[('"yyyy"', "length")] is None
    assert (
        calls[("newBuilder()", "registerAdapter")]
        == "src/com/ex/Builder.java:Builder.registerAdapter"
    )
    assert calls[("", "Json")] == "src/com/ex/Json.java:Json"  # through the class import
    assert calls[("Arrays", "asList")] is None  # java.util
    assert calls[("", "Bag")] == "src/com/ex/common/TestTypes.java:TestTypes.Bag"


def test_python_imports_re_exports_fixtures_and_attributes() -> None:
    table = SymbolTable(
        [
            _d("tests/test_testing.py", "echo"),
            _d("src/flask/app.py", "Flask", "class"),
            _d("tests/test_config.py", "Flask", "class", "test_custom"),
            _d("tests/conftest.py", "purge_module"),
            _d("src/flask/ctx.py", "append", "method", "Stack"),
            _d("src/flask/ctx.py", "push", "method", "Stack"),
        ],
        [
            _r("src/flask/cli.py", "echo", "click"),
            _r("src/flask/cli.py", "echo"),
            _r("examples/app.py", "Flask"),
            _r("tests/test_instance.py", "purge_module"),
            _r("src/flask/ctx.py", "append", "self.items"),
            _r("src/flask/ctx.py", "push", "self"),
        ],
        [
            ("src/flask/cli.py", "click", "click", ""),
            ("src/flask/cli.py", "echo", "click", "echo"),
            ("examples/app.py", "Flask", "flask", "Flask"),
            ("src/flask/__init__.py", "Flask", ".app", "Flask"),
        ],
    )
    calls = {(r.file, r.qualifier, r.name): _resolved(table, r) for r in table.refs}
    assert calls[("src/flask/cli.py", "click", "echo")] is None
    assert calls[("src/flask/cli.py", "", "echo")] is None  # `from click import echo`
    assert calls[("examples/app.py", "", "Flask")] == "src/flask/app.py:Flask"  # re-exported
    assert calls[("tests/test_instance.py", "", "purge_module")] == "tests/conftest.py:purge_module"
    assert calls[("src/flask/ctx.py", "self.items", "append")] is None  # a list's
    assert calls[("src/flask/ctx.py", "self", "push")] == "src/flask/ctx.py:Stack.push"


def _ocaml_calls(tmp_path: Path, files: dict[str, str]) -> dict[str, list[str]]:
    """What each definition of ``files`` calls, as qualified names."""
    parser, chunker = TreeSitterParser(), SemanticChunker(merge_tokens=0, min_tokens=1)
    store = SymbolStore("ocaml", tmp_path)
    parsed = [parser.parse_file(path, source, "ocaml") for path, source in files.items()]
    store.replace_files([file_symbols(p, chunker.chunk_file(p)) for p in parsed])
    table = store.load()
    return {d.name: [c.qualified_name for _, c in table.calls_in(d)] for d in table.defs}


def _ocaml_resolved(tmp_path: Path, files: dict[str, str]) -> list[tuple]:
    parser, chunker = TreeSitterParser(), SemanticChunker(merge_tokens=0, min_tokens=1)
    store = SymbolStore("ocaml-regression", tmp_path)
    parsed = [parser.parse_file(path, source, "ocaml") for path, source in files.items()]
    store.replace_files([file_symbols(p, chunker.chunk_file(p)) for p in parsed])
    table = store.load()
    return [
        (
            r.file,
            r.line,
            r.qualifier,
            r.name,
            (d.file, d.qualified_name, d.start) if (d := table.resolve(r)) else None,
        )
        for r in table.refs
    ]


def test_ocaml_external_shadows_older_function(tmp_path: Path) -> None:
    resolved = _ocaml_resolved(
        tmp_path,
        {
            "main.ml": (
                'let save x = x\nexternal save : int -> int = "c_save"\nlet run x = save x\n'
            )
        },
    )
    assert resolved == [("main.ml", 3, "", "save", ("main.ml", "save", 2))]


def test_ocaml_recursive_modules_see_each_other(tmp_path: Path) -> None:
    resolved = _ocaml_resolved(
        tmp_path,
        {
            "main.ml": (
                "module type S = sig val g : int -> int end\n"
                "module rec A : S = struct let g x = B.g x end\n"
                "and B : S = struct let g x = x end\n"
                "module C = struct let g x = D.g x end\n"
                "module D = struct let g x = x end\n"
            )
        },
    )
    assert resolved == [
        ("main.ml", 2, "B", "g", ("main.ml", "B.g", 3)),
        ("main.ml", 4, "D", "g", None),
    ]


def test_ocaml_recursive_module_before_same_line_redefinition(tmp_path: Path) -> None:
    resolved = _ocaml_resolved(
        tmp_path,
        {
            "main.ml": (
                "module type S = sig val g : int -> int end\n"
                "module rec A : S = struct let g x = B.g x end "
                "and B : S = struct let g x = x end module B = Other.B\n"
            )
        },
    )
    assert resolved == [("main.ml", 2, "B", "g", ("main.ml", "B.g", 2))]


def test_ocaml_qualified_calls_through_opens(tmp_path: Path) -> None:
    resolved = _ocaml_resolved(
        tmp_path,
        {
            "files.ml": "module Sub = struct let deep x = x end\n",
            "main.ml": (
                "open Files\nlet from_file x = Sub.deep x\n"
                "module Local = struct module Sub = struct let deep x = x end end\n"
                "let from_local x = let open Local in Sub.deep x\n"
                "module Sub = struct let other x = x end\n"
                "let shadowed x = Sub.deep x\n"
                "module Outer = struct module Sub = struct let deep x = x end end\n"
                "open Outer\nlet later_open x = Sub.deep x\n"
                "module Empty = struct module Sub = struct let other x = x end end\n"
                "open Empty\nlet blocked x = Sub.deep x\n"
            ),
        },
    )
    assert resolved == [
        ("main.ml", 2, "Sub", "deep", ("files.ml", "Sub.deep", 1)),
        ("main.ml", 4, "Sub", "deep", ("main.ml", "Local.Sub.deep", 3)),
        ("main.ml", 6, "Sub", "deep", None),
        ("main.ml", 9, "Sub", "deep", ("main.ml", "Outer.Sub.deep", 7)),
        ("main.ml", 12, "Sub", "deep", None),
    ]


def test_ocaml_open_missing_value_falls_back_but_binding_blocks(tmp_path: Path) -> None:
    resolved = _ocaml_resolved(
        tmp_path,
        {
            "main.ml": (
                "let f x = x\n"
                "module Older = struct let g x = x end\n"
                "module Empty = struct let other x = x end\n"
                "open Older\nopen Empty\n"
                "let use_f x = f x\nlet use_g x = g x\n"
                "module Block = struct let f = 1 end\nopen Block\n"
                "let blocked x = f x\n"
                "module Unknown = Other.Module\nopen Unknown\n"
                "let unknown x = g x\n"
            )
        },
    )
    assert resolved == [
        ("main.ml", 6, "", "f", ("main.ml", "f", 1)),
        ("main.ml", 7, "", "g", ("main.ml", "Older.g", 2)),
        ("main.ml", 10, "", "f", None),
        ("main.ml", 13, "", "g", ("main.ml", "Older.g", 2)),
    ]


def test_ocaml_open_wrapped_file_module_and_unknown_alias(tmp_path: Path) -> None:
    resolved = _ocaml_resolved(
        tmp_path,
        {
            "cohttp_hegel/gen.ml": "let cut x = x\n",
            "main.ml": (
                "let save x = x\nmodule O = Codefmt\nopen O\n"
                "let use_save x = save x\nopen Cohttp_hegel\nlet use_cut x = Gen.cut x\n"
            ),
        },
    )
    assert resolved == [
        ("main.ml", 4, "", "save", ("main.ml", "save", 1)),
        ("main.ml", 6, "Gen", "cut", ("cohttp_hegel/gen.ml", "cut", 1)),
    ]


def test_ocaml_local_open_does_not_use_same_named_wrapped_file(tmp_path: Path) -> None:
    files = {
        "o/gen.ml": "let cut x = x\n",
        "gen.ml": "let cut x = x\n",
        "main.ml": "module O = struct end\nopen O\nlet f x = Gen.cut x\n",
    }
    assert _ocaml_resolved(tmp_path, files) == [("main.ml", 3, "Gen", "cut", ("gen.ml", "cut", 1))]
    del files["gen.ml"]
    assert _ocaml_resolved(tmp_path / "without-global", files) == [
        ("main.ml", 3, "Gen", "cut", None)
    ]


def test_ocaml_open_same_named_alias_can_reach_wrapped_file(tmp_path: Path) -> None:
    resolved = _ocaml_resolved(
        tmp_path,
        {
            "cohttp_hegel/gen.ml": "let cut x = x\n",
            "main.ml": "module Cohttp_hegel = Cohttp_hegel\nopen Cohttp_hegel\nlet f x = Gen.cut x\n",
        },
    )
    assert resolved == [("main.ml", 3, "Gen", "cut", ("cohttp_hegel/gen.ml", "cut", 1))]


def test_ocaml_conditional_file_uses_legacy_resolution_across_files(tmp_path: Path) -> None:
    resolved = _ocaml_resolved(
        tmp_path,
        {
            "lib.ml": "#if FOO\nlet run x = x\n#endif\n",
            "main.ml": "let use x = Lib.run x\n",
        },
    )
    assert ("main.ml", 1, "Lib", "run", ("lib.ml", "run", 2)) in resolved


def test_ocaml_conditional_file_resolves_with_legacy_order(tmp_path: Path) -> None:
    resolved = _ocaml_resolved(
        tmp_path,
        {"main.ml": "#if FOO\nlet use x = run x\n#endif\nlet run x = x\n"},
    )
    assert ("main.ml", 2, "", "run", ("main.ml", "run", 4)) in resolved


def test_ocaml_alias_file_fallback_and_shadowing(tmp_path: Path) -> None:
    resolved = _ocaml_resolved(
        tmp_path,
        {
            "body.ml": "let write x = x\n",
            "io.ml": "let write x = x\nmodule Sub = struct let deep x = x end\n",
            "main.ml": (
                "module Body = Body\nlet body x = Body.write x\n"
                "module IO = IO\nopen IO\nlet bare x = write x\n"
                "let qualified x = Sub.deep x\n"
                "module Missing = Other.Missing\nopen Missing\nlet absent x = deep x\n"
                "module Body = struct let other x = x end\nlet blocked x = Body.write x\n"
            ),
        },
    )
    assert resolved == [
        ("main.ml", 2, "Body", "write", ("body.ml", "write", 1)),
        ("main.ml", 5, "", "write", ("io.ml", "write", 1)),
        ("main.ml", 6, "Sub", "deep", ("io.ml", "Sub.deep", 2)),
        ("main.ml", 9, "", "deep", None),
        ("main.ml", 11, "Body", "write", None),
    ]


def test_ocaml_test_module_does_not_export_bindings(tmp_path: Path) -> None:
    resolved = _ocaml_resolved(
        tmp_path,
        {
            "files.ml": (
                "let before x = x\nmodule Earlier = struct let save x = x end\n"
                "module Aliased = struct let save x = x end\n"
                'let%test_module "test" = (module struct\n'
                "  let before x = x\n  let hidden x = x\n  let after x = x\n"
                "  module Hidden = struct let run x = x end\n"
                "  module Earlier = struct let other x = x end\n"
                "  module Aliased = Other.Aliased\nend)\n"
                "let%lwt after x = x\nmodule Public = struct let run x = x end\n"
            ),
            "main.ml": (
                "let a x = Files.before x\nlet b x = Files.hidden x\n"
                "let c x = Files.after x\nlet d x = Files.Hidden.run x\n"
                "let e x = Files.Public.run x\nlet f x = Files.Earlier.save x\n"
                "let g x = Files.Aliased.save x\n"
            ),
        },
    )
    assert resolved == [
        ("main.ml", 1, "Files", "before", ("files.ml", "before", 1)),
        ("main.ml", 2, "Files", "hidden", None),
        ("main.ml", 3, "Files", "after", ("files.ml", "after", 12)),
        ("main.ml", 4, "Files.Hidden", "run", None),
        ("main.ml", 5, "Files.Public", "run", ("files.ml", "Public.run", 13)),
        ("main.ml", 6, "Files.Earlier", "save", ("files.ml", "Earlier.save", 2)),
        ("main.ml", 7, "Files.Aliased", "save", ("files.ml", "Aliased.save", 3)),
    ]


def test_ocaml_resolves_bindings_in_source_order(tmp_path: Path) -> None:
    parser, chunker = TreeSitterParser(), SemanticChunker(merge_tokens=0, min_tokens=1)
    files = {
        "lib/files.ml": "let save x = x\nlet save x = x + 1\n",
        "lib/main.ml": (
            "let clamp x = max x 1\n"
            "let max x y = x\n"
            "let save x = x\n"
            "open Files\n"
            "let use x = save x\n"
            "let save x = save (x + 1)\n"
            "let external_ x = Files.save x\n"
        ),
    }
    parsed = [parser.parse_file(path, source, "ocaml") for path, source in files.items()]
    store = SymbolStore("ocaml-order", tmp_path)
    store.replace_files([file_symbols(p, chunker.chunk_file(p)) for p in parsed])
    table = store.load()
    resolved = [
        (r.line, (d.file, d.start) if (d := table.resolve(r)) else None) for r in table.refs
    ]
    assert resolved == [
        (1, None),
        (5, ("lib/files.ml", 2)),
        (6, ("lib/files.ml", 2)),
        (7, ("lib/files.ml", 2)),
    ]


def test_ocaml_shadowing_and_recursive_groups(tmp_path: Path) -> None:
    parser, chunker = TreeSitterParser(), SemanticChunker(merge_tokens=0, min_tokens=1)
    files = {
        "lib/files.ml": "let save x = x\nlet save = Base.memo1\n",
        "lib/main.ml": (
            "let later x = x\nlet before x = later x\n"
            "let later = Base.memo1\nlet blocked x = later x\n"
            "let first x = x\nlet same x = first x let first x = x\n"
            "let rec a x = b x and b x = a x\n"
            "module Inner = struct let run x = x let call x = run x end\n"
            "module Files = Other.Files\nlet alias x = Files.save x\n"
            "let run x = x\nclass c = object val run = 1 method go x = run x end\n"
        ),
        "lib/client.ml": "let call x = Files.save x\n",
    }
    parsed = [parser.parse_file(path, source, "ocaml") for path, source in files.items()]
    store = SymbolStore("ocaml-shadow", tmp_path)
    store.replace_files([file_symbols(p, chunker.chunk_file(p)) for p in parsed])
    table = store.load()
    resolved = [
        (r.file, r.line, r.name, (d.file, d.start) if (d := table.resolve(r)) else None)
        for r in table.refs
    ]
    assert resolved == [
        ("lib/main.ml", 2, "later", ("lib/main.ml", 1)),
        ("lib/main.ml", 4, "later", None),
        ("lib/main.ml", 6, "first", ("lib/main.ml", 5)),
        ("lib/main.ml", 7, "b", ("lib/main.ml", 7)),
        ("lib/main.ml", 7, "a", ("lib/main.ml", 7)),
        ("lib/main.ml", 8, "run", ("lib/main.ml", 8)),
        ("lib/main.ml", 10, "save", None),
        ("lib/client.ml", 1, "save", None),
    ]


def test_ocaml_local_module_open_and_scope_order(tmp_path: Path) -> None:
    calls = _ocaml_calls(
        tmp_path,
        {
            "lib/main.ml": (
                "module M = struct let run x = x end\n"
                "let before x = M.run x\n"
                "let opened x = let open M in run x\n"
                "module M = struct let other x = x end\n"
                "let hidden x = M.run x\n"
            ),
        },
    )
    assert calls["before"] == ["M.run"]
    assert calls["opened"] == ["M.run"]
    assert calls["hidden"] == []


def test_ocaml_local_modules_are_not_exported(tmp_path: Path) -> None:
    calls = _ocaml_calls(
        tmp_path,
        {
            "lib/main.ml": "let f x = let module Hidden = struct let run x = x end in Hidden.run x\n",
            "lib/client.ml": "let client x = Main.Hidden.run x\n",
        },
    )
    assert calls["client"] == []


def test_ocaml_let_module_functions_resolve_only_in_scope(tmp_path: Path) -> None:
    resolved = _ocaml_resolved(
        tmp_path,
        {
            "main.ml": (
                "let test_module () =\n"
                "  let module M = struct\n"
                "    let hidden x = x\n"
                "    let inner x = hidden x\n"
                "  end in\n"
                "  M.inner 1\n"
                "let outside x = M.inner x\n"
            ),
            "client.ml": "let outside x = Main.M.inner x\n",
        },
    )
    assert resolved == [
        ("main.ml", 4, "", "hidden", ("main.ml", "test_module.M.hidden", 3)),
        ("main.ml", 6, "M", "inner", ("main.ml", "test_module.M.inner", 4)),
        ("main.ml", 7, "M", "inner", None),
        ("client.ml", 1, "Main.M", "inner", None),
    ]


def test_ocaml_let_module_order_shadowing_and_recursion(tmp_path: Path) -> None:
    resolved = _ocaml_resolved(
        tmp_path,
        {
            "main.ml": (
                "let run x = x\n"
                "let f () =\n"
                "  let module M = struct\n"
                "    let before x = run x\n"
                "    let run x = x\n"
                "    let after x = run x\n"
                "    let rec loop x = loop x\n"
                "    let run = 1\n"
                "    let blocked x = run x\n"
                "    module N = struct let nested x = x end\n"
                "    let call x = N.nested x\n"
                "  end in\n"
                "  let module M = struct let run x = x end in\n"
                "  M.run 1\n"
            ),
        },
    )
    assert resolved == [
        ("main.ml", 4, "", "run", ("main.ml", "run", 1)),
        ("main.ml", 6, "", "run", ("main.ml", "f.M.run", 5)),
        ("main.ml", 7, "", "loop", ("main.ml", "f.M.loop", 7)),
        ("main.ml", 9, "", "run", None),
        ("main.ml", 11, "N", "nested", ("main.ml", "f.M.N.nested", 10)),
        ("main.ml", 14, "M", "run", ("main.ml", "f.M.run", 13)),
    ]


def test_ocaml_local_module_shadows_parameter_without_exporting(tmp_path: Path) -> None:
    resolved = _ocaml_resolved(
        tmp_path,
        {
            "main.ml": (
                "module F (M : S) = struct\n"
                "  let unknown x = M.run x\n"
                "  let local x = let module M = struct let run x = x end in M.run x\n"
                "  let alias x = let module M = Other in M.run x\n"
                "end\n"
            ),
            "client.ml": "let outside x = Main.F.M.run x\n",
        },
    )
    assert resolved == [
        ("main.ml", 3, "M", "run", ("main.ml", "F.local.M.run", 3)),
        ("client.ml", 1, "Main.F.M", "run", None),
    ]


def test_ocaml_open_let_modules_respects_scope(tmp_path: Path) -> None:
    resolved = _ocaml_resolved(
        tmp_path,
        {
            "main.ml": (
                "let f () =\n"
                "  let module M = struct let run x = x end in\n"
                "  let a x = let open M in run x in\n"
                "  let module N = struct open M let call x = run x end in\n"
                "  N.call 1\n"
            ),
            "client.ml": "let outside x = Main.M.run x\n",
        },
    )
    assert resolved == [
        ("main.ml", 3, "", "run", ("main.ml", "f.M.run", 2)),
        ("main.ml", 4, "", "run", ("main.ml", "f.M.run", 2)),
        ("main.ml", 5, "N", "call", ("main.ml", "f.N.call", 4)),
        ("client.ml", 1, "Main.M", "run", None),
    ]


def test_ocaml_same_line_local_module_definitions_are_not_guessed(tmp_path: Path) -> None:
    resolved = _ocaml_resolved(
        tmp_path,
        {
            "main.ml": (
                "let a () = let module M = struct let run x = x end in M.run 1 "
                "let b () = let module M = struct let run x = x end in M.run 2\n"
            ),
        },
    )
    assert resolved == [
        ("main.ml", 1, "M", "run", None),
        ("main.ml", 1, "M", "run", None),
    ]


def test_ocaml_functor_argument_functions_are_not_module_members(tmp_path: Path) -> None:
    resolved = _ocaml_resolved(
        tmp_path,
        {
            "main.ml": (
                "module M = struct\n"
                "  include F (struct\n"
                "    let rec run x = run x\n"
                "    let call x = run x\n"
                "  end)\n"
                "end\n"
                "let outside x = M.run x\n"
            ),
        },
    )
    assert resolved == [
        ("main.ml", 3, "", "run", ("main.ml", "M.run", 3)),
        ("main.ml", 4, "", "run", ("main.ml", "M.run", 3)),
        ("main.ml", 7, "M", "run", None),
    ]


def test_ocaml_functor_argument_modules_and_values_are_private(tmp_path: Path) -> None:
    resolved = _ocaml_resolved(
        tmp_path,
        {
            "main.ml": (
                "module M = struct\n"
                "  let run x = x\n"
                "  include F (struct\n"
                "    let run = 1\n"
                "    module Hidden = struct let deep x = x end\n"
                "  end)\n"
                "end\n"
                "let call x = M.run x\n"
                "let hidden x = M.Hidden.deep x\n"
            ),
        },
    )
    assert resolved == [
        ("main.ml", 8, "M", "run", ("main.ml", "M.run", 2)),
        ("main.ml", 9, "M.Hidden", "deep", None),
    ]


def test_ocaml_old_bindings_without_module_bodies_are_conservative(tmp_path: Path) -> None:
    parser = TreeSitterParser()
    parsed = parser.parse_file(
        "main.ml", "module M = struct let run x = x end\nlet f x = M.run x\n", "ocaml"
    )
    store = SymbolStore("old-ocaml-bindings", tmp_path)
    store.replace_files([file_symbols(parsed, [])])
    with sqlite3.connect(store.db_path) as conn:
        conn.execute("DELETE FROM ocaml_bindings WHERE kind = 'module_body'")
    table = store.load()
    assert table.resolve(table.refs[0]) is None


def test_ocaml_nested_modules_do_not_export_shadowed_or_future_names(tmp_path: Path) -> None:
    calls = _ocaml_calls(
        tmp_path,
        {
            "lib/main.ml": (
                "module M = struct let run x = x end\n"
                "module M = struct let early x = run x let run x = x end\n"
                "module M = struct let other x = x end\n"
            ),
            "lib/client.ml": "let client x = Main.M.run x\n",
        },
    )
    assert calls["early"] == []
    assert calls["client"] == []


def test_ocaml_resolution_with_many_unrelated_functions(tmp_path: Path) -> None:
    source = "".join(f"let unrelated_{i} x = x\n" for i in range(200))
    source += "let target x = x\nlet use x = target x\n"
    calls = _ocaml_calls(tmp_path, {"lib/main.ml": source})
    assert calls["use"] == ["target"]


def test_ocaml_qualified_lookup_and_diagram_use_file_modules(tmp_path: Path) -> None:
    parser, chunker = TreeSitterParser(), SemanticChunker(merge_tokens=0, min_tokens=1)
    files = {
        "lib/files.ml": "let save x = x\nlet save x = x + 1\nmodule Sub = struct let save x = x end\n",
        "lib/other.ml": "let save x = x\n",
    }
    parsed = [parser.parse_file(path, source, "ocaml") for path, source in files.items()]
    store = SymbolStore("ocaml-lookup", tmp_path)
    store.replace_files([file_symbols(p, chunker.chunk_file(p)) for p in parsed])
    table = store.load()
    assert [(d.file, d.start) for d in table.lookup("Files.save")] == [("lib/files.ml", 2)]
    assert (
        find_definition(table, "Files.save").file,
        find_definition(table, "Files.save").start,
    ) == ("lib/files.ml", 2)
    assert [(d.file, d.start) for d in table.lookup("Lib.Files.Sub.save")] == [("lib/files.ml", 3)]
    assert table.lookup("Unknown.save") == []


def test_ocaml_prefixed_qualified_lookup_and_ambiguity(tmp_path: Path) -> None:
    parser, chunker = TreeSitterParser(), SemanticChunker(merge_tokens=0, min_tokens=1)
    source = (
        "module Identifier = struct module Mk = struct\n"
        "let library_parameter x = x\n"
        "let library_parameter x = x + 1\n"
        "let local x = let module Hidden = struct let secret y = y end in Hidden.secret x\n"
        "end end\n"
    )
    parsed = parser.parse_file("src/model/paths.ml", source, "ocaml")
    store = SymbolStore("full-lookup", tmp_path)
    store.replace_files([file_symbols(parsed, chunker.chunk_file(parsed))])
    table = store.load()
    name = "Odoc_model.Paths.Identifier.Mk.library_parameter"
    assert [(d.file, d.start) for d in table.lookup(name)] == [("src/model/paths.ml", 3)]
    assert find_definition(table, name).start == 3
    assert table.lookup("ODOCMODEL.paths.identifier.mk.libraryParameter") == table.lookup(name)
    assert table.lookup("Unknown.library_parameter") == []
    assert table.lookup("Odoc_model.Mk.library_parameter") == []
    assert table.lookup("Odoc_model.Paths.Identifier.Mk.Hidden.secret") == []

    other = parser.parse_file("other/paths.ml", source, "ocaml")
    store.replace_files([file_symbols(other, chunker.chunk_file(other))])
    table = store.load()
    assert len(table.lookup(name)) == 2
    with pytest.raises(AmbiguousTargetError):
        find_definition(table, name)
    assert [d.file for d in table.lookup("Model.Paths.Identifier.Mk.library_parameter")] == [
        "src/model/paths.ml"
    ]


def test_qualified_lookup_keeps_interface_and_other_language_fallbacks() -> None:
    table = SymbolTable(
        [
            _d("lib/files.ml", "save"),
            _d("lib/files.mli", "save"),
            _d("lib/other.ml", "save"),
            _d("service.py", "work"),
        ],
        [],
        [],
    )
    assert {d.file for d in table.lookup("Files.save")} == {"lib/files.ml", "lib/files.mli"}
    assert table.lookup("Unknown.save") == []
    assert [d.file for d in table.lookup("Unknown.work")] == ["service.py"]


def test_ocaml_qualified_lookup_does_not_broaden_to_other_languages() -> None:
    table = SymbolTable([_d("lib/files.ml", "save"), _d("service.py", "save")], [], [])
    assert [d.file for d in table.lookup("Files.save")] == ["lib/files.ml"]
    assert find_definition(table, "Files.save").file == "lib/files.ml"


def test_ocaml_calls_resolve_through_modules(tmp_path: Path) -> None:
    files = {
        "lib/files.ml": "let save x = x\nmodule Sub = struct let deep x = save x end\n",
        "lib/list.ml": "type map = int\nlet map f x = f x\nlet twice x = map x\n",
        "lib/use.ml": "open Files\nlet opened x = save x\nlet nested x = Files.Sub.deep x\n",
        "bin/main.ml": (
            "let library x = Lib.Files.save x\n"
            "let unopened x = save x\n"
            "let standard x = List.map x\n"  # not lib/list.ml
            "let other x = Base.Files.save x\n"  # another project's
        ),
    }
    calls = _ocaml_calls(tmp_path, files)
    assert calls["deep"] == calls["opened"] == calls["library"] == ["save"]
    assert calls["nested"] == ["Sub.deep"]
    assert calls["twice"] == ["map"]  # the function, not the type
    assert calls["unopened"] == calls["standard"] == calls["other"] == []


def test_ocaml_opens_only_count_where_they_are_in_effect(tmp_path: Path) -> None:
    files = {
        "lib/files.ml": "let save x = x\n",
        "lib/main.ml": (
            "let before x = save x\n"
            "let local x = let open Files in save x\n"
            "let short x = Files.(save x)\n"
            "module M = struct\n  open Files\n  let inside x = save x\nend\n"
            "module I = struct\n  include Files\n  let included x = save x\nend\n"
            "module F (Files : S) = struct\n  open Files\n  let functor_ x = save x\nend\n"
            "let after x = save x\n"
        ),
    }
    calls = _ocaml_calls(tmp_path, files)
    assert calls["local"] == calls["short"] == calls["inside"] == calls["included"] == ["save"]
    assert calls["before"] == calls["functor_"] == calls["after"] == []


def test_ocaml_method_calls_only_reach_methods_of_a_known_class(tmp_path: Path) -> None:
    files = {
        "lib/store.ml": "let load x = x\nclass store = object method load x = x end\n",
        "lib/main.ml": (
            "let run x = x\n"
            "class c = object (me)\n"
            "  method go x = me#step x\n"
            "  method step x = me#run x\n"  # inherited, not the function
            "end\n"
            "let named store = store#load 1\n"
            "let unknown x = x#load 1\n"
        ),
    }
    calls = _ocaml_calls(tmp_path, files)
    assert calls["go"] == ["c.step"]
    assert calls["named"] == ["store.load"]
    assert calls["step"] == calls["unknown"] == []


def test_dart_import_resolution() -> None:
    defs = [
        DefRow("pubspec.yaml", "name", "", "key", 1, 1, None, "name: my_app"),
        DefRow("lib/src/foo.dart", "Foo", "", "class", 1, 5, "c1"),
        DefRow("lib/src/bar.dart", "barFn", "", "function", 1, 3, "c2"),
        DefRow("lib/src/main.dart", "main", "", "function", 1, 10, "c3"),
    ]
    imports = [
        ("lib/src/main.dart", "foo", "package:my_app/src/foo.dart", ""),
        ("lib/src/main.dart", "", "bar.dart", ""),
        ("lib/src/main.dart", "", "dart:io", ""),
    ]
    table = SymbolTable(defs, [], imports)

    # package: URI maps to lib/
    assert table.imported_files("package:my_app/src/foo.dart", "", "lib/src/main.dart") == {
        "lib/src/foo.dart"
    }
    # Relative path resolves from importing file's directory
    assert table.imported_files("bar.dart", "", "lib/src/main.dart") == {"lib/src/bar.dart"}
    # dart: URI is treated as outside code
    assert table.imported_files("dart:io", "", "lib/src/main.dart") is None
    # Only explicit `as` binds a name
    assert "foo" in table.imports["lib/src/main.dart"]
    assert "bar" not in table.imports["lib/src/main.dart"]


def test_dart_call_prefers_class_over_unnamed_constructor() -> None:
    cls = DefRow("foo.dart", "Foo", "", "class", 1, 5, None)
    ctor = DefRow("foo.dart", "Foo", "Foo", "constructor", 2, 2, None)
    table = SymbolTable([cls, ctor], [], [("main.dart", "foo.dart", "foo.dart", "")])
    assert table.resolve(RefRow("main.dart", None, "Foo", "", 3)) == cls


def test_dart_builtin_members_are_language_specific() -> None:
    for name in (
        "cancel",
        "listen",
        "dispose",
        "addListener",
        "removeListener",
        "firstWhere",
        "complete",
        "whereType",
    ):
        dart = DefRow("other.dart", name, "Other", "method", 1, 2, None)
        python = DefRow("other.py", name, "Other", "method", 1, 2, None)
        table = SymbolTable([dart, python], [], [])
        assert table.resolve(RefRow("main.dart", None, name, "_sub", 3)) is None
        assert table.resolve(RefRow("main.py", None, name, "_sub", 3)) == python


def test_dart_package_import_matches_package_name() -> None:
    table = SymbolTable(
        defs=[
            DefRow("packages/alpha/pubspec.yaml", "name", "", "key", 1, 1, None, "name: alpha"),
            DefRow("packages/beta/pubspec.yaml", "name", "", "key", 1, 1, None, "name: beta"),
            DefRow("packages/alpha/lib/src/utils.dart", "helper", "", "function", 1, 3, "c1"),
            DefRow("packages/beta/lib/src/utils.dart", "helper", "", "function", 1, 3, "c2"),
            DefRow("packages/alpha/lib/main.dart", "main", "", "function", 1, 4, "c3"),
        ],
        refs=[
            RefRow("packages/alpha/lib/main.dart", "c3", "helper", "", 2),
        ],
        imports=[
            (
                "packages/alpha/lib/main.dart",
                "package:alpha/src/utils.dart",
                "package:alpha/src/utils.dart",
                "",
            ),
        ],
    )
    assert table.module_files("package:alpha/src/utils.dart", "packages/alpha/lib/main.dart") == [
        "packages/alpha/lib/src/utils.dart"
    ]
    assert table.module_files("package:beta/src/utils.dart", "packages/alpha/lib/main.dart") == [
        "packages/beta/lib/src/utils.dart"
    ]
    assert table.module_files("package:gamma/src/utils.dart", "packages/alpha/lib/main.dart") == []


def test_dart_barrel_and_pubspec_resolution(tmp_path: Path) -> None:
    parser = TreeSitterParser()
    store = SymbolStore("dart", tmp_path)
    files = {
        "pubspec.yaml": "name: app\n",
        "packages/folder/pubspec.yaml": "name: 'widgets' # public name\n",
        "lib/main.dart": """import 'package:app/api.dart';
import 'package:http/http.dart' as http;
void main() { render(); http.fetch(); }
""",
        "lib/api.dart": "export 'package:widgets/widgets.dart';",
        "packages/folder/lib/widgets.dart": """export 'src/widget.dart';
export 'package:app/api.dart';
import 'internal.dart';
""",
        "packages/folder/lib/src/widget.dart": "void render() {}",
        "packages/folder/lib/internal.dart": "void render() {}",
        "lib/http.dart": "void fetch() {}",
    }
    store.replace_files(
        [
            file_symbols(
                parse_document(path, content, "yaml")
                if path.endswith(".yaml")
                else parser.parse_file(path, content, "dart"),
                [],
            )
            for path, content in files.items()
        ]
    )
    table = store.load()
    main = "lib/main.dart"
    assert table.imported_files("package:app/api.dart", "", main) == {
        "lib/api.dart",
        "packages/folder/lib/widgets.dart",
        "packages/folder/lib/src/widget.dart",
    }
    assert table.imported_files("package:folder/widgets.dart", "", main) is None
    assert table.imported_files("package:http/http.dart", "", main) is None
    assert (
        _resolved(table, RefRow(main, None, "render", "", 3))
        == "packages/folder/lib/src/widget.dart:render"
    )
    assert table.resolve(RefRow(main, None, "fetch", "http", 3)) is None


def test_dart_invalid_manifest_does_not_claim_local_files() -> None:
    for content in ("name: [broken", "environment:\n  name: http", "name: null"):
        manifest = parse_document("pubspec.yaml", content, "yaml")
        defs = file_symbols(manifest, []).defs
        defs.append(DefRow("lib/http.dart", "fetch", "", "function", 1, 1, None))
        table = SymbolTable(defs, [], [])
        assert table.imported_files("package:http/http.dart", "", "lib/main.dart") is None


def test_dart_parts_are_visible_to_library_and_importers(tmp_path: Path) -> None:
    parser = TreeSitterParser()
    store = SymbolStore("parts", tmp_path)
    files = {
        "lib/todo.dart": "part 'state.dart'; void update() { emit(State()); }",
        "lib/state.dart": "part of 'todo.dart'; class State {}",
        "lib/api.dart": "export 'todo.dart';",
        "main.dart": "import 'lib/api.dart'; void main() { State(); }",
        "other.dart": "class State {} void emit() {}",
    }
    store.replace_files(
        [
            file_symbols(parser.parse_file(path, source, "dart"), [])
            for path, source in files.items()
        ]
    )
    table = store.load()
    for caller in ("lib/todo.dart", "main.dart"):
        assert _resolved(table, RefRow(caller, None, "State", "", 1)) == "lib/state.dart:State"
    assert table.resolve(RefRow("lib/todo.dart", None, "emit", "", 1)) is None
    assert table.imported_files("lib/state.dart", "", "main.dart") == {"lib/state.dart"}


def test_solidity_calls_link_only_to_a_known_contract() -> None:
    files = {
        "src/Base.sol": """\
contract Root { function _init() internal {} }
contract Base is Root {
    modifier only() { _; }
    function hook() internal virtual { _init(); }
}
""",
        "src/Token.sol": """\
interface IToken { function transfer(address to) external; }
contract Token is IToken { function transfer(address to) public {} }
""",
        "src/Vault.sol": """\
contract Vault is Base {
    IToken token;
    function known() external only { token.transfer(a); hook(); _init(); }
    function unknown(address a) external { a.transfer(1); item.transfer(a); find().transfer(a); }
    function outside() external { transfer(a); }
    function hook() internal override { super.hook(); }
    function own() external { this.known(); new Token(); }
}
""",
        "src/Diamond.sol": """\
contract Top { function f() public virtual {} function g() public virtual {} }
contract Left is Top { function f() public virtual override { super.f(); } }
contract Right is Top { function g() public virtual override {} }
contract Bottom is Left, Right {
    function f() public override { super.f(); }
    function g() public override { ok || super.g(); !super.f(); ok ? 1 : Top.f(); }
}
""",
    }
    parser = TreeSitterParser()
    facts = [file_symbols(parser.parse_file(f, s, "solidity"), []) for f, s in files.items()]
    table = SymbolTable([d for f in facts for d in f.defs], [r for f in facts for r in f.refs], [])
    calls = {d.qualified_name: [c.qualified_name for _, c in table.calls_in(d)] for d in table.defs}
    assert calls["Vault.known"] == ["Base.only", "IToken.transfer", "Vault.hook", "Root._init"]
    assert calls["Vault.unknown"] == []
    assert calls["Vault.outside"] == []  # not a member of Vault or the contracts above it
    assert calls["Vault.hook"] == ["Base.hook"]
    assert calls["Vault.own"] == ["Vault.known", "Token"]
    assert calls["Left.f"] == ["Top.f"]
    assert calls["Bottom.f"] == ["Left.f"]  # the parent both bases share comes last
    assert calls["Bottom.g"] == ["Right.g", "Left.f", "Top.f"]
