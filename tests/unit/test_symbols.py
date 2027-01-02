"""Unit tests for the symbol table: call resolution, neighbours, file graph and repo map."""

from __future__ import annotations

from pathlib import Path

import pytest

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


def test_elixir_local_and_qualified_calls_resolve_to_module_functions() -> None:
    parsed = TreeSitterParser().parse_file(
        "lib/greeter.ex",
        "defmodule MyApp.Greeter do\n"
        "  def greet(name) do\n"
        "    helper(name)\n"
        "    MyApp.Greeter.helper(name)\n"
        "  end\n"
        "\n"
        "  def helper(value), do: value\n"
        "end\n",
        "elixir",
    )
    facts = file_symbols(parsed, [])
    table = SymbolTable(facts.defs, facts.refs, [])
    helper = next(d for d in facts.defs if d.name == "helper")
    helper_refs = [r for r in facts.refs if r.name == "helper"]
    assert len(helper_refs) == 2
    assert all(table.resolve(ref) == helper for ref in helper_refs)


def test_elixir_calls_follow_aliases_imports_and_the_own_module() -> None:
    files = {
        "lib/helpers.ex": (
            "defmodule MyApp.Helpers do\n"
            "  def format(x), do: x\n"
            "  def helper(x), do: x\n"
            "end\n"
            "defmodule MyApp.Other do\n"
            "  def reject(list, fun), do: list\n"
            "  def to_string(x), do: x\n"
            "end\n"
        ),
        "lib/alpha.ex": "defmodule MyApp.Alpha do\n  def value, do: 1\nend\n",
        "lib/beta.ex": "defmodule MyApp.Beta do\n  def value, do: 2\nend\n",
        "lib/calls.ex": (
            "defmodule MyApp.Calls do\n"
            "  alias MyApp.Helpers\n"
            "  alias MyApp.Helpers, as: H\n"
            "  alias MyApp.{Alpha, Beta}\n"
            "  import MyApp.Helpers\n"
            "\n"
            "  def helper(x), do: x\n"
            "\n"
            "  def run(list) do\n"
            "    Enum.reject(list, fn x -> x end)\n"
            "    Helpers.format(list)\n"
            "    H.format(list)\n"
            "    MyApp.Helpers.format(list)\n"
            "    format(list)\n"
            "    Alpha.value()\n"
            "    Beta.value()\n"
            "    helper(list)\n"
            "    __MODULE__.helper(list)\n"
            "    to_string(list)\n"
            "    missing(list)\n"
            "  end\n"
            "end\n"
        ),
    }
    parser = TreeSitterParser()
    defs: list[DefRow] = []
    refs: list[RefRow] = []
    imports: list[tuple[str, str, str, str]] = []
    for path, source in files.items():
        facts = file_symbols(parser.parse_file(path, source, "elixir"), [])
        defs += facts.defs
        refs += facts.refs
        imports += [(path, name, module, original) for name, module, original in facts.imports]
    table = SymbolTable(defs, refs, imports)
    resolved = {(r.qualifier, r.name): table.resolve(r) for r in refs if r.file == "lib/calls.ex"}
    assert resolved[("Enum", "reject")] is None
    assert resolved[("Helpers", "format")].qualified_name == "MyApp.Helpers.format"  # type: ignore[union-attr]
    assert resolved[("H", "format")].qualified_name == "MyApp.Helpers.format"  # type: ignore[union-attr]
    assert resolved[("MyApp.Helpers", "format")].qualified_name == "MyApp.Helpers.format"  # type: ignore[union-attr]
    assert resolved[("", "format")].qualified_name == "MyApp.Helpers.format"  # type: ignore[union-attr]
    assert resolved[("Alpha", "value")].qualified_name == "MyApp.Alpha.value"  # type: ignore[union-attr]
    assert resolved[("Beta", "value")].qualified_name == "MyApp.Beta.value"  # type: ignore[union-attr]
    assert resolved[("", "helper")].qualified_name == "MyApp.Calls.helper"  # type: ignore[union-attr]
    assert resolved[("__MODULE__", "helper")].qualified_name == "MyApp.Calls.helper"  # type: ignore[union-attr]
    assert resolved[("", "to_string")] is None
    assert resolved[("", "missing")] is None


def test_elixir_macro_and_function_with_same_name_take_the_first_in_the_module() -> None:
    files = {
        "lib/ecto.ex": (
            "defmodule MyApp.Ecto do\n"
            "  defmacro from(query) do\n"
            "    query\n"
            "  end\n"
            "\n"
            "  def from(query) do\n"
            "    query\n"
            "  end\n"
            "\n"
            "  def run(query) do\n"
            "    from(query)\n"
            "  end\n"
            "end\n"
        ),
        "lib/ecto_extra.ex": ("defmodule MyApp.Ecto do\n  def from(query), do: query\nend\n"),
        "lib/caller.ex": (
            "defmodule MyApp.Caller do\n"
            "  def run(query) do\n"
            "    MyApp.Ecto.from(query)\n"
            "  end\n"
            "end\n"
        ),
    }
    parser = TreeSitterParser()
    defs: list[DefRow] = []
    refs: list[RefRow] = []
    for path, source in files.items():
        facts = file_symbols(parser.parse_file(path, source, "elixir"), [])
        defs += facts.defs
        refs += facts.refs
    table = SymbolTable(defs, refs, [])

    first = min(
        (d for d in defs if d.file == "lib/ecto.ex" and d.name == "from"), key=lambda d: d.start
    )
    local = next(r for r in refs if r.file == "lib/ecto.ex" and r.name == "from")
    assert table.resolve(local) == first
    external = next(r for r in refs if r.file == "lib/caller.ex" and r.name == "from")
    assert table.resolve(external) is None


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


def test_lua_calls_resolve_through_require(tmp_path: Path) -> None:
    files = {
        "app/util.lua": "local M = {}\nfunction M.helper()\n  return 1\nend\nreturn M\n",
        "app/other.lua": "local M = {}\nfunction M.helper()\n  return 2\nend\nreturn M\n",
        "lua/app/deep.lua": "local M = {}\nfunction M.helper()\n  return 3\nend\nreturn M\n",
        "spec/upgrade_helpers.lua": (
            "local M = {}\nfunction M.helper()\n  return 4\nend\nreturn M\n"
        ),
        "main.lua": (
            'local util = require("app.util")\n'
            'local other = require("app.other")\n'
            'local helpers = require "spec/upgrade_helpers"\n'
            "\n"
            "function run()\n"
            "  return util.helper() + other.helper() + helpers.helper()\n"
            "end\n"
        ),
    }
    parser, chunker = TreeSitterParser(), SemanticChunker(merge_tokens=0, min_tokens=1)
    store = SymbolStore("repo", tmp_path)
    facts = []
    for path, source in files.items():
        parsed = parser.parse_file(path, source, "lua")
        facts.append(file_symbols(parsed, chunker.chunk_file(parsed)))
    store.replace_files(facts)
    table = store.load()

    # `helper` is defined in four files; the require is what says which one a call means.
    calls = {r.qualifier: r for r in table.refs if r.file == "main.lua" and r.name == "helper"}
    assert table.resolve(calls["util"]).file == "app/util.lua"  # type: ignore[union-attr]
    assert table.resolve(calls["other"]).file == "app/other.lua"  # type: ignore[union-attr]
    # A module named by path (`require "spec/upgrade_helpers"`) resolves to its file too.
    assert table.resolve(calls["helpers"]).file == "spec/upgrade_helpers.lua"  # type: ignore[union-attr]
    # Neovim-style layout: the module also lives under `lua/`.
    assert table.imported_files("app.deep", "", "main.lua") == {"lua/app/deep.lua"}
    assert table.imported_files("socket", "", "main.lua") is None


def test_lua_require_picks_the_definition_matching_the_object() -> None:
    # One required file defines the name twice (`ltn12.sink.table` beside
    # `ltn12.source.table`); the object called on picks between them.
    table = SymbolTable(
        [
            _d("ltn12.lua", "table", "function", "ltn12.sink"),
            _d("ltn12.lua", "table", "function", "ltn12.source"),
        ],
        [
            _r("main.lua", "table", "ltn12.sink"),
            _r("main.lua", "table", "ltn12.source"),
        ],
        [("main.lua", "ltn12", "ltn12", "")],
    )
    assert _resolved(table, table.refs[0]) == "ltn12.lua:ltn12.sink.table"
    assert _resolved(table, table.refs[1]) == "ltn12.lua:ltn12.source.table"


def test_lua_folder_module_includes_the_other_files_in_its_folder() -> None:
    # `wibox.layout.fixed` is a folder module: `horizontal` lives in the
    # sibling file, not in `init.lua`, and is found when `init.lua` has no match.
    table = SymbolTable(
        [
            _d("wibox/layout/fixed/init.lua", "new", "function", "fixed"),
            _d("wibox/layout/fixed/horizontal.lua", "horizontal", "function", "fixed"),
            _d("wibox/layout/fixed/vertical.lua", "vertical", "function", "fixed"),
            _d("elsewhere/horizontal.lua", "horizontal", "function", "fixed"),
        ],
        [_r("main.lua", "horizontal", "fixed")],
        [("main.lua", "fixed", "wibox.layout.fixed", "")],
    )
    assert table.module_files("wibox.layout.fixed", "main.lua") == ["wibox/layout/fixed/init.lua"]
    assert _resolved(table, table.refs[0]) == "wibox/layout/fixed/horizontal.lua:fixed.horizontal"


def test_lua_call_below_a_folder_module_is_linked() -> None:
    # `local wibox = require("wibox")`, then `wibox.layout.fixed.horizontal()`:
    # the require links only `wibox/init.lua`; the call looks below its
    # folder only because that file has no match.
    table = SymbolTable(
        [
            _d("wibox/init.lua", "new", "function", "wibox"),
            _d("wibox/layout/fixed/horizontal.lua", "horizontal", "function", "fixed"),
            _d("elsewhere/horizontal.lua", "horizontal", "function", "fixed"),
        ],
        [_r("main.lua", "horizontal", "wibox.layout.fixed")],
        [("main.lua", "wibox", "wibox", "")],
    )
    assert table.imported_files("wibox", "", "main.lua") == {"wibox/init.lua"}
    assert _resolved(table, table.refs[0]) == "wibox/layout/fixed/horizontal.lua:fixed.horizontal"


def test_lua_call_to_a_definition_in_the_calling_file_wins_over_the_required_one() -> None:
    # `local M = require("base.widget")` and `function M.draw()` in this file:
    # the one-letter object name still means the definition here.
    table = SymbolTable(
        [
            _d("screen.lua", "draw", "function", "M"),
            _d("base/widget.lua", "draw", "function", "M"),
        ],
        [_r("screen.lua", "draw", "M")],
        [("screen.lua", "M", "base.widget", "")],
    )
    assert _resolved(table, table.refs[0]) == "screen.lua:M.draw"


def test_lua_and_python_imports_of_one_module_do_not_share_a_cache_entry() -> None:
    # With both `config.lua` and `config.py` in the repo, each language's
    # import of `config` must find its own file.
    table = SymbolTable(
        [_d("config.lua", "run"), _d("config.py", "run")],
        [],
        [("main.lua", "config", "config", ""), ("main.py", "config", "config", "")],
    )
    assert table.module_files("config", "main.lua") == ["config.lua"]
    assert table.module_files("config", "main.py") == ["config.py"]
    assert table.imported_files("config", "", "main.lua") == {"config.lua"}
    assert table.imported_files("config", "", "main.py") == {"config.py"}


def test_lua_call_uses_the_definition_in_the_calling_file_first() -> None:
    # `local socket = require("socket.core")` beside `function socket.connect_any()`
    # in this file: a call here means the definition here.
    table = SymbolTable(
        [
            _d("driver.lua", "connect_any", "function", "socket"),
            _d("socket/core.lua", "connect_any", "function", "socket"),
        ],
        [_r("driver.lua", "connect_any", "socket")],
        [("driver.lua", "socket", "socket.core", "")],
    )
    assert _resolved(table, table.refs[0]) == "driver.lua:socket.connect_any"


def test_the_object_pick_for_imported_files_is_lua_only() -> None:
    # In Go, `config.Validate(nil)` must not take the object-matching pick
    # inside the imported package's files.
    table = SymbolTable(
        [
            _d("config/config.go", "Validate", "method", "Config"),
            _d("config/config.go", "Validate", "method", "Other"),
        ],
        [_r("main.go", "Validate", "config")],
        [("main.go", "config", "example.com/app/config", "")],
    )
    assert _resolved(table, table.refs[0]) is None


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


def test_perl_calls_link_only_to_their_package_and_never_to_builtins() -> None:
    greet = DefRow("lib/Zoo/Dog.pm", "greet", "Zoo.Dog", "function", 3, 5, None)
    basename = DefRow("ack.pl", "basename", "main", "function", 10, 12, None)
    shift = DefRow("lib/Queue.pm", "shift", "Queue", "function", 7, 9, None)
    table = SymbolTable([greet, basename, shift], [], [])
    # `Zoo::Dog::greet()` (qualifier already normalised to dots) reaches the sub in
    # package `Zoo.Dog`; `File::Basename->basename` never reaches ack's own `basename`.
    assert table.resolve(RefRow("main.pl", None, "greet", "Zoo.Dog", 4)) == greet
    assert table.resolve(RefRow("ack.pl", None, "basename", "File.Basename", 20)) is None
    # Bare `shift` is Perl's own, not the Queue package's sub.
    assert table.resolve(RefRow("main.pl", None, "shift", "", 4)) is None


def test_perl_package_matching_compares_the_whole_name_and_search_finds_packages() -> None:
    server = DefRow(
        "lib/Mojo/IOLoop/Server.pm", "new", "Mojo.IOLoop.Server", "function", 1, 3, None
    )
    other = DefRow("lib/Mojo/Server.pm", "new", "Mojo.Server", "function", 1, 3, None)
    greet = DefRow("lib/Zoo/Dog.pm", "greet", "Zoo.Dog", "function", 3, 5, None)
    dog = DefRow("lib/Zoo/Dog.pm", "Dog", "Zoo", "module", 1, 1, None)
    unshift = DefRow("lib/Queue.pm", "unshift", "Queue", "function", 1, 3, None)
    pack = DefRow("lib/Queue.pm", "pack", "Queue", "function", 1, 3, None)
    stat = DefRow("lib/Queue.pm", "stat", "Queue", "function", 1, 3, None)
    mkdir = DefRow("lib/Queue.pm", "mkdir", "Queue", "function", 1, 3, None)
    table = SymbolTable([server, other, greet, dog, unshift, pack, stat, mkdir], [], [])
    # The whole package name must match, not just its last part.
    assert table.resolve(RefRow("main.pl", None, "new", "Mojo.IOLoop.Server", 4)) == server
    assert table.resolve(RefRow("main.pl", None, "new", "Mojo.Server", 4)) == other
    # A chained call's qualifier is not a plain package name, so it still links.
    assert table.resolve(RefRow("main.pl", None, "greet", "Zoo.Dog->new()", 4)) == greet
    # More perlfunc built-ins never resolve to project subs either.
    for name in ("unshift", "pack", "stat", "mkdir"):
        assert table.resolve(RefRow("main.pl", None, name, "", 4)) is None
    # Searching `Zoo::Dog` finds the package stored as `Dog` in `Zoo`.
    assert table.lookup("Zoo::Dog") == [dog]


def test_perl_calls_skip_packages_and_scoped_lookup_stays_in_its_container() -> None:
    plugin = DefRow("lib/Mojolicious.pm", "plugin", "Mojolicious", "function", 3, 5, None)
    package = DefRow(
        "lib/Mojolicious/generate.pm", "plugin", "Mojolicious.generate", "module", 1, 1, None
    )
    std_sort = DefRow("src/sort.cpp", "sort", "std", "function", 1, 3, None)
    own_sort = DefRow("src/util.py", "sort", "", "function", 1, 3, None)
    table = SymbolTable([plugin, package, std_sort, own_sort], [], [])
    # `$app->plugin` reaches the sub, not the package that shares its short name.
    assert table.resolve(RefRow("main.pl", None, "plugin", "app", 4)) == plugin
    # `std::sort` finds only the sort in `std`, never any other sort in the repo.
    assert table.lookup("std::sort") == [std_sort]
    assert table.lookup("other::sort") == []


def test_lookup_keeps_a_ruby_class_whose_own_name_holds_colons() -> None:
    parsed = TreeSitterParser().parse_file(
        "lib/foo.rb", "class Foo::Bar\n  def run\n    1\n  end\nend\n", "ruby"
    )
    facts = file_symbols(parsed, [])
    table = SymbolTable(facts.defs, facts.refs, [])
    klass = next(d for d in facts.defs if d.kind == "class")
    method = next(d for d in facts.defs if d.kind == "method")
    # `Foo::Bar` is the class's whole name, not `Bar` in `Foo`, and its methods still resolve.
    assert klass.name == "Foo::Bar"
    assert table.lookup("Foo::Bar") == [klass]
    assert table.lookup("Foo::Bar.run") == [method]
    assert table.lookup("Bar") == []


def test_lookup_finds_a_method_even_with_a_dotted_heading() -> None:
    heading = parse_document("docs/api.md", "# Flask.run\n\nStarts the server.\n", "markdown")
    method = DefRow("src/flask/app.py", "run", "Flask", "method", 10, 20, None)
    table = SymbolTable([*file_symbols(heading, []).defs, method], [], [])
    # A docs heading named `Flask.run` must not hide the real `Flask.run` method.
    assert table.lookup("Flask.run") == [method]


def test_julia_calls_link_only_to_their_module_and_types_keep_their_calls() -> None:
    length = DefRow("src/foo.jl", "length", "Base", "function", 1, 1, None)
    parse = DefRow("src/text.jl", "parse", "", "function", 1, 3, None)
    helper = DefRow("src/demo.jl", "helper", "Demo", "function", 5, 7, None)
    foo = DefRow("src/types.jl", "Foo", "", "struct", 1, 4, None)
    ctor = DefRow("src/types.jl", "Foo", "", "function", 6, 6, None)
    table = SymbolTable([length, parse, helper, foo, ctor], [], [])
    # Plain `length(x)` is not `Base.length(f::Foo)`, and `JSON.parse(x)` is not this
    # repository's `parse`; only a matching module qualifier links.
    assert table.resolve(RefRow("src/foo.jl", None, "length", "", 10)) is None
    assert table.resolve(RefRow("src/foo.jl", None, "length", "Base", 10)) == length
    assert table.resolve(RefRow("src/text.jl", None, "parse", "JSON", 5)) is None
    assert table.resolve(RefRow("src/demo.jl", None, "helper", "Demo", 20)) == helper
    # `Foo(1)` constructs the type, even though an outer constructor shares its name.
    assert table.resolve(RefRow("src/types.jl", None, "Foo", "", 12)) == foo


def test_julia_own_module_definitions_link_without_the_module_name() -> None:
    module = DefRow("src/HTTP.jl", "HTTP", "", "module", 1, 30, None)
    response = DefRow("src/http/Types.jl", "Response", "", "struct", 1, 4, None)
    parentcols = DefRow("src/DataFrames.jl", "parentcols", "", "function", 40, 45, None)
    frames = DefRow("src/DataFrames.jl", "DataFrames", "", "module", 1, 90, None)
    helper = DefRow("src/HTTP.jl", "serve", "HTTP", "function", 10, 20, None)
    copy = DefRow("src/base.jl", "copy", "Base", "function", 1, 3, None)
    table = SymbolTable([module, response, parentcols, frames, helper, copy], [], [])
    # `module HTTP` includes Types.jl, which never names the module: `HTTP.Response`
    # still reaches the type defined there without a module, and a plain call from
    # the included file reaches the main file's `HTTP.serve`.
    assert table.resolve(RefRow("src/HTTP.jl", None, "Response", "HTTP", 25)) == response
    assert table.resolve(RefRow("src/DataFrames.jl", None, "DataFrames", "", 95)) == frames
    assert table.resolve(RefRow("src/http/Types.jl", None, "serve", "", 8)) == helper
    assert table.resolve(RefRow("src/use.jl", None, "parentcols", "DataFrames", 3)) == parentcols
    # Inside `Base.copy(a) = copy(a.map)`, the plain `copy` is not the method itself:
    # `Base` here is a qualifier, not a `module` block in this repository.
    assert table.resolve(RefRow("src/base.jl", None, "copy", "", 2)) is None


def test_julia_bare_calls_reach_only_own_or_main_module_definitions() -> None:
    http = DefRow("src/HTTP.jl", "HTTP", "", "module", 1, 30, None)
    serve = DefRow("src/HTTP.jl", "serve", "HTTP", "function", 10, 20, None)
    websockets = DefRow("WebSockets/WebSockets.jl", "WebSockets", "", "module", 1, 30, None)
    isready = DefRow("WebSockets/WebSockets.jl", "isready", "WebSockets", "function", 5, 7, None)
    testselect = DefRow("test/Select.jl", "TestSelect", "", "module", 1, 30, None)
    fun = DefRow("test/Select.jl", "fun", "TestSelect", "function", 5, 7, None)
    table = SymbolTable([http, serve, websockets, isready, testselect, fun], [], [])
    # From a file in the HTTP package (which defines no module itself), a bare call
    # reaches the package's main module HTTP, not WebSockets or a test module.
    assert table.resolve(RefRow("src/http/Types.jl", None, "serve", "", 8)) == serve
    assert table.resolve(RefRow("src/http/Types.jl", None, "isready", "", 8)) is None
    assert table.resolve(RefRow("test/other.jl", None, "fun", "", 8)) is None
    # A file that defines its own module reaches that module's definitions.
    assert table.resolve(RefRow("test/Select.jl", None, "fun", "", 9)) == fun


def test_lookup_puts_the_exact_full_name_first() -> None:
    other = DefRow("lib/Mojo/Server/PSGI.pm", "run", "Mojo.Server.PSGI", "function", 1, 3, None)
    exact = DefRow(
        "lib/Mojolicious/Command/psgi.pm", "run", "Mojolicious.Command.psgi", "function", 1, 3, None
    )
    table = SymbolTable([other, exact], [], [])
    # Both match the last container part; the exact full name comes first.
    assert table.lookup("Mojolicious::Command::psgi::run") == [exact, other]


def test_julia_bare_calls_do_not_reach_qualified_definitions_under_own_module() -> None:
    tables = DefRow("test/tables.jl", "TestTables", "", "module", 1, 30, None)
    size = DefRow("test/tables.jl", "size", "TestTables.Base", "function", 5, 7, None)
    table = SymbolTable([tables, size], [], [])
    # `TestTables.Base` starts with this file's module name, but `Base` is a
    # qualifier, not a module block: `size(df)` here is not that method.
    assert table.resolve(RefRow("test/tables.jl", None, "size", "", 12)) is None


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


def _scala_table(tmp_path: Path, files: dict[str, str]) -> SymbolTable:
    parser, chunker = TreeSitterParser(), SemanticChunker(merge_tokens=0, min_tokens=1)
    store = SymbolStore("repo", tmp_path)
    parsed = [
        parser.parse_file(path, source, "java" if path.endswith(".java") else "scala")
        for path, source in files.items()
    ]
    store.replace_files([file_symbols(p, chunker.chunk_file(p)) for p in parsed])
    return store.load()


def test_scala_calls_resolve_across_files(tmp_path: Path) -> None:
    table = _scala_table(
        tmp_path,
        {
            "src/acme/core/User.scala": (
                "package acme.core\n"
                "case class User(name: String)\n"
                "object User {\n"
                "  def parse(s: String): User = new User(s)\n"
                "}\n"
            ),
            "src/other/User.scala": "package other\nclass User\n",
            "src/acme/app/Main.scala": (
                "package acme.app\n"
                "import acme.core.User\n"
                "import scala.concurrent.Future\n"
                "object Main {\n"
                '  def make() = User("a")\n'
                '  def read() = User.parse("a")\n'
                "  def wait() = Future(1)\n"
                "  def all() = make()\n"
                "}\n"
            ),
            "src/other/Future.scala": "package other\nclass Future\n",
        },
    )
    main = "src/acme/app/Main.scala"

    def target(name: str) -> tuple[str, str] | None:
        found = table.resolve(_ref(table, main, name))  # type: ignore[arg-type]
        return (found.file, found.qualified_name) if found else None

    # The import decides which User, and its companion object doesn't make it ambiguous.
    assert target("User") == ("src/acme/core/User.scala", "User")
    assert target("parse") == ("src/acme/core/User.scala", "User.parse")
    assert target("make") == (main, "Main.make")
    assert target("Future") is None  # the standard library's


def test_scala_standard_methods_are_not_linked_to_a_lone_definition(tmp_path: Path) -> None:
    table = _scala_table(
        tmp_path,
        {
            "Settings.scala": "class Settings {\n  def getOrElse(k: String) = k\n}\n",
            "a.sc": 'def f(o: Option[Int]) = o.getOrElse("x")\n',
            "b.sc": 'def g(settings: Settings) = settings.getOrElse("x")\n',
        },
    )
    assert table.resolve(_ref(table, "a.sc", "getOrElse")) is None  # type: ignore[arg-type]
    found = table.resolve(_ref(table, "b.sc", "getOrElse"))  # type: ignore[arg-type]
    assert found is not None and found.file == "Settings.scala"


def test_scala_local_functions_are_only_visible_where_they_are(tmp_path: Path) -> None:
    table = _scala_table(
        tmp_path,
        {
            "a.scala": (
                "object A {\n"
                "  def spawn() = {\n"
                "    def convert(x: Int) = x\n"
                "    convert(1)\n"
                "  }\n"
                "}\n"
            ),
            "b.scala": "object B {\n  def go(path: Path) = path.convert(1)\n}\n",
            "c.scala": "object C {\n  def go(convert: Int => Int) = convert(1)\n}\n",
        },
    )
    found = table.resolve(_ref(table, "a.scala", "convert"))  # type: ignore[arg-type]
    assert found is not None and found.qualified_name == "A.spawn.convert"
    assert table.resolve(_ref(table, "b.scala", "convert")) is None  # type: ignore[arg-type]
    assert table.resolve(_ref(table, "c.scala", "convert")) is None  # type: ignore[arg-type]


FEN = "core/src/main/scala/format/Fen.scala"
SCALA_PACKAGES = {
    FEN: (
        "package chess\npackage format\n"
        "object FullFen {\n  def clean(s: String) = s\n}\n"
        "class Reader\n"
    ),
    "core/src/main/scala/other.scala": "package other\nclass Reader\nclass FullFen\n",
    "core/src/main/scala/syntax.scala": (
        "package chess\npackage object syntax {\n  def show(s: String) = s\n}\n"
    ),
    "core/src/main/scala/concurrent/Future.scala": "package chess.concurrent\nclass Future\n",
    "core/src/main/java/chess/Clock.java": "package chess;\nclass Clock { static void tick() {} }\n",
}


@pytest.mark.parametrize(
    ("header", "call", "expected"),
    [
        ("import chess.format.FullFen", "FullFen.clean(s)", f"{FEN}:FullFen.clean"),
        ("import chess.format.Reader", "new Reader(s)", f"{FEN}:Reader"),
        ("import chess.format.{Reader => R}", "new R(s)", None),  # a known limit
        ("import chess.format.{FullFen => Full}", "Full.clean(s)", f"{FEN}:FullFen.clean"),
        ("import chess.format.FullFen.clean", "clean(s)", f"{FEN}:FullFen.clean"),
        ("package chess\nimport format.Reader", "new Reader(s)", f"{FEN}:Reader"),
        ("package chess.app\nimport format.Reader", "new Reader(s)", None),  # not in `chess`
        ("import other.Reader", "new Reader(s)", "core/src/main/scala/other.scala:Reader"),
        ("import chess.syntax.show", "show(s)", "core/src/main/scala/syntax.scala:syntax.show"),
        ("import chess.Clock", "Clock.tick()", "core/src/main/java/chess/Clock.java:Clock.tick"),
        # The standard library's, though a folder here is called `scala/concurrent`.
        ("import scala.concurrent.Future", "new Future(s)", None),
        ("package chess\nimport scala.concurrent.Future", "new Future(s)", None),
    ],
)
def test_scala_imports_follow_packages_not_folders(
    tmp_path: Path, header: str, call: str, expected: str | None
) -> None:
    source = f"{header}\nobject Main {{\n  def go(s: String) = {call}\n}}\n"
    table = _scala_table(tmp_path, {**SCALA_PACKAGES, "app/Main.scala": source})
    (ref,) = (r for r in table.refs if r.file == "app/Main.scala")
    found = table.resolve(ref)
    assert (found and f"{found.file}:{found.qualified_name}") == expected


@pytest.mark.parametrize("companion_first", [False, True])
@pytest.mark.parametrize(
    "written", ["class Fen", "trait Fen", "enum Fen:\n  case A", "opaque type Fen = String"]
)
def test_scala_types_and_their_companion_objects_are_one_definition(
    tmp_path: Path, written: str, companion_first: bool
) -> None:
    parts = [written, "object Fen:\n  def apply(s: String): Fen = make(s)"]
    if companion_first:
        parts.reverse()
    files = {
        "Fen.scala": "package chess\n" + "\n".join(parts) + "\n",
        "app/Main.scala": "package chess\nobject Main:\n  def go(s: String) = Fen(s)\n",
    }
    table = _scala_table(tmp_path, files)
    found = table.resolve(_ref(table, "app/Main.scala", "Fen"))  # type: ignore[arg-type]
    assert found is not None and (found.file, found.start) == ("Fen.scala", 2)
    # Another type of that name, in another file, is still another definition.
    table = _scala_table(tmp_path, {"other/Fen.scala": "package other\ntrait Fen\n"})
    assert table.resolve(_ref(table, "app/Main.scala", "Fen")) is None  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("files", "source", "expected"),
    [
        # Every Scala file has a `Left`, so another one must be in scope.
        ({"a.scala": "package a\nobject Ior {\n  class Left\n}\n"}, "package b", None),
        ({"a.scala": "package a\nobject Ior {\n  class Left\n}\n"}, "package a", None),
        ({"a.scala": "package a\nclass Left\n"}, "package b", None),
        ({"a.scala": "package a\nclass Left\n"}, "", None),
        ({"a/Left.java": "package a;\nclass Left {}\n"}, "package b", None),
        # In scope: the same package, its package object, an import or the same file.
        ({"a.scala": "package a\nclass Left\n"}, "package a", "a.scala:Left"),
        ({"a.scala": "class Left\n"}, "", "a.scala:Left"),
        ({"a/Left.java": "package a;\nclass Left {}\n"}, "package a", "a/Left.java:Left"),
        (
            {"a.scala": "package object a {\n  def Left(n: Int) = n\n}\n"},
            "package a",
            "a.scala:a.Left",
        ),
        ({"a.scala": "package a\nclass Left\n"}, "import a.Left", "a.scala:Left"),
        (
            {"a.scala": "package a\nobject Ior {\n  class Left\n}\n"},
            "import a.Ior.Left",
            "a.scala:Ior.Left",
        ),
        ({}, "object Ior {\n  class Left\n}", "app/Main.scala:Ior.Left"),
    ],
)
def test_scala_standard_names_only_link_to_what_is_in_scope(
    tmp_path: Path, files: dict[str, str], source: str, expected: str | None
) -> None:
    main = f"{source}\nobject Main {{\n  def go() = Left(1)\n}}\n"
    table = _scala_table(tmp_path, {**files, "app/Main.scala": main})
    found = table.resolve(_ref(table, "app/Main.scala", "Left"))  # type: ignore[arg-type]
    assert (found and f"{found.file}:{found.qualified_name}") == expected


def test_scala_names_of_the_project_link_from_any_package(tmp_path: Path) -> None:
    files = {
        "a.scala": "package a\nclass Ior\n",
        "b.scala": "package b\nobject Main {\n  def go() = Ior(1)\n}\n",
    }
    table = _scala_table(tmp_path, files)
    found = table.resolve(_ref(table, "b.scala", "Ior"))  # type: ignore[arg-type]
    assert found is not None and found.file == "a.scala"


def test_scala_types_with_a_companion_object_are_ranked_by_their_uses(tmp_path: Path) -> None:
    files = {
        "Form.scala": (
            "package data\ntrait Form\nobject Form {\n  def single(s: String): Form = make(s)\n}\n"
        ),
        "app/Main.scala": (
            "package app\nimport data.Form\n"
            'object Main {\n  def a() = Form.single("a")\n  def b() = Form.single("b")\n}\n'
        ),
    }
    incoming = _scala_table(tmp_path, files).incoming()
    assert incoming[("Form.scala", 2)] == 2  # the trait, which stands for both


def test_java_imports_scala_code_by_package(tmp_path: Path) -> None:
    java = "import chess.format.FullFen;\nclass App { void go() { FullFen.clean(s); } }\n"
    table = _scala_table(tmp_path, {**SCALA_PACKAGES, "app/App.java": java})
    found = table.resolve(_ref(table, "app/App.java", "clean"))  # type: ignore[arg-type]
    assert found is not None and found.file == FEN


def test_kotlin_imports_pick_the_class_among_two_of_the_same_name(tmp_path: Path) -> None:
    helper = "package com.acme.{}\n\nobject Helper {{\n    fun go() {{}}\n}}\n"
    files = {
        "src/com/acme/app/Main.kt": (
            "package com.acme.app\n\nimport com.acme.util.Helper\n\n"
            "class Main {\n    fun run() {\n        Helper.go()\n    }\n}\n"
        ),
        "src/com/acme/util/Helper.kt": helper.format("util"),
        "src/com/acme/legacy/Helper.kt": helper.format("legacy"),
    }
    parser, chunker = TreeSitterParser(), SemanticChunker(merge_tokens=0, min_tokens=1)
    store = SymbolStore("repo", tmp_path)
    parsed = [parser.parse_file(path, source, "kotlin") for path, source in files.items()]
    store.replace_files([file_symbols(p, chunker.chunk_file(p)) for p in parsed])
    table = store.load()
    found = table.resolve(_ref(table, "src/com/acme/app/Main.kt", "go"))  # type: ignore[arg-type]
    assert found is not None and found.file == "src/com/acme/util/Helper.kt"
    assert ("src/com/acme/app/Main.kt", "src/com/acme/util/Helper.kt") in table.file_edges()


def _kotlin_table(tmp_path: Path, files: dict[str, str]) -> SymbolTable:
    parser, chunker = TreeSitterParser(), SemanticChunker(merge_tokens=0, min_tokens=1)
    store = SymbolStore("repo", tmp_path)
    parsed = [parser.parse_file(path, source, "kotlin") for path, source in files.items()]
    store.replace_files([file_symbols(p, chunker.chunk_file(p)) for p in parsed])
    return store.load()


def _kotlin_target(table: SymbolTable, file: str, name: str) -> str | None:
    found = table.resolve(_ref(table, file, name))  # type: ignore[arg-type]
    return f"{found.file}:{found.qualified_name}" if found else None


def test_kotlin_imports_find_a_file_outside_its_package_folder(tmp_path: Path) -> None:
    helper = "package com.acme.{}\n\nobject Helper {{\n    fun process() {{}}\n}}\n"
    table = _kotlin_table(
        tmp_path,
        {
            "src/Main.kt": (
                "package com.acme.app\n\nimport com.acme.util.Helper\n\n"
                "class Main {\n    fun run() {\n        Helper.process()\n    }\n}\n"
            ),
            # Kotlin doesn't need a file in its package's folder.
            "src/util/Helper.kt": helper.format("util"),
            "src/legacy/Helper.kt": helper.format("legacy"),
        },
    )
    assert _kotlin_target(table, "src/Main.kt", "process") == "src/util/Helper.kt:Helper.process"


REQUEST_BODY = """\
package okhttp3

import java.io.File

abstract class RequestBody {
    companion object {
        @JvmStatic
        fun File.asRequestBody(): RequestBody {
            return create()
        }
    }
}

fun String.toBody(): RequestBody = create()

fun close() {}
"""


def _upload(package: str, imports: str = "") -> str:
    return (
        f"package {package}\n\nimport java.io.File\n{imports}\n"
        "class Upload {\n"
        "    fun send() {\n"
        '        File("a").asRequestBody()\n'
        '        File("a").close()\n'
        "    }\n"
        "}\n"
    )


@pytest.mark.parametrize(
    ("package", "imports", "expected"),
    [
        # An extension in the same package, or one the file imports by name.
        ("okhttp3", "", "okhttp/RequestBody.kt:RequestBody.asRequestBody"),
        (
            "com.acme",
            "import okhttp3.RequestBody.Companion.asRequestBody\n",
            "okhttp/RequestBody.kt:RequestBody.asRequestBody",
        ),
        # Elsewhere, and not imported: the library's own method, for all we know.
        ("com.acme", "", None),
    ],
)
def test_kotlin_calls_on_a_library_type_reach_this_repositorys_extensions(
    tmp_path: Path, package: str, imports: str, expected: str | None
) -> None:
    table = _kotlin_table(
        tmp_path,
        {"okhttp/RequestBody.kt": REQUEST_BODY, "app/Upload.kt": _upload(package, imports)},
    )
    assert _kotlin_target(table, "app/Upload.kt", "asRequestBody") == expected
    # `close` in the same package is no extension of `File`: `File.close()` isn't it.
    assert _kotlin_target(table, "app/Upload.kt", "close") is None


def test_scala_packages_are_replaced_and_deleted_with_their_file(tmp_path: Path) -> None:
    _scala_table(tmp_path, {"a.scala": "package old\nclass A\n", "b.scala": "package b\nclass B\n"})
    table = _scala_table(tmp_path, {"a.scala": "package a\nclass A\n"})
    assert table.imported_files("old", "A", "c.scala") is None
    assert table.imported_files("a", "A", "c.scala") == {"a.scala"}
    store = SymbolStore("repo", tmp_path)
    store.delete_files(["a.scala"])
    assert store.load().imported_files("a", "A", "c.scala") is None
    assert store.load().imported_files("b", "B", "c.scala") == {"b.scala"}
    store.reset()
    assert store.load().imported_files("b", "B", "c.scala") is None


def _zig_table(tmp_path: Path, files: dict[str, str]) -> SymbolTable:
    parser, chunker = TreeSitterParser(), SemanticChunker(merge_tokens=0, min_tokens=1)
    store = SymbolStore("repo", tmp_path)
    facts = []
    for path, source in files.items():
        language = "python" if path.endswith(".py") else "zig"
        parsed = parser.parse_file(path, source, language)
        facts.append(file_symbols(parsed, chunker.chunk_file(parsed)))
    store.replace_files(facts)
    return store.load()


def _zig_calls(table: SymbolTable, file: str) -> list[tuple[str, str | None]]:
    out = []
    for ref in sorted((r for r in table.refs if r.file == file), key=lambda r: r.line):
        target = table.resolve(ref)
        found = f"{target.file}:{target.qualified_name}" if target else None
        out.append((ref.name, found))
    return out


def test_zig_calls_stay_in_zig(tmp_path: Path) -> None:
    table = _zig_table(
        tmp_path,
        {
            "src/main.zig": "fn run() void {\n    parse();\n    load_config();\n}\n",
            "src/parse.zig": "pub fn parse() void {}\n",
            "tools/config.py": "def load_config():\n    pass\n",
        },
    )

    assert _zig_calls(table, "src/main.zig") == [
        ("parse", "src/parse.zig:parse"),
        ("load_config", None),
    ]


def test_zig_calls_follow_imports_and_aliases(tmp_path: Path) -> None:
    main = """\
fn run() !void {
    try std.testing.expectEqual(1, 1);
    try expectEqual(2, 2);
    _ = Uri.parse("a");
    _ = lib.Server.start();
    _ = Server.start();
}

const std = @import("std");
const testing = std.testing;
const expectEqual = testing.expectEqual;
const Uri = @import("net/Uri.zig");
const lib = @import("net/lib.zig");
const Server = lib.Server;
"""
    table = _zig_table(
        tmp_path,
        {
            "src/main.zig": main,
            "src/check.zig": "pub fn expectEqual(a: u8, b: u8) void {}\n",
            "src/other.zig": "pub fn parse(s: []const u8) void {}\n",
            "src/net/Uri.zig": "pub fn parse(s: []const u8) void {}\n",
            "src/net/lib.zig": 'pub const Server = @import("server.zig").Server;\n',
            "src/net/server.zig": "pub const Server = struct {\n    pub fn start() void {}\n};\n",
        },
    )

    assert _zig_calls(table, "src/main.zig") == [
        ("expectEqual", None),
        ("expectEqual", None),
        ("parse", "src/net/Uri.zig:parse"),
        ("start", "src/net/server.zig:Server.start"),
        ("start", "src/net/server.zig:Server.start"),
    ]


def test_zig_short_calls_need_a_written_type(tmp_path: Path) -> None:
    main = """\
const std = @import("std");
const List = @import("list.zig").List;

const Holder = struct {
    items: List = .init(),
};

fn run() !void {
    const a: List = .init();
    const b: std.ArrayList(u8) = .init();
    var c: ?*List = try .init();
    c = .init();
}
"""
    table = _zig_table(
        tmp_path,
        {
            "src/main.zig": main,
            "src/list.zig": "pub const List = struct {\n    pub fn init() List {}\n};\n",
        },
    )

    assert _zig_calls(table, "src/main.zig") == [
        ("init", "src/list.zig:List.init"),
        ("init", "src/list.zig:List.init"),
        ("ArrayList", None),
        ("init", None),  # the standard library's type
        ("init", "src/list.zig:List.init"),
    ]


def test_zig_values_from_the_standard_library_are_outside_code(tmp_path: Path) -> None:
    main = """\
const std = @import("std");
const log = std.log.scoped(.server);

fn run() void {
    log.debug("start", .{});
}
"""
    table = _zig_table(tmp_path, {"main.zig": main, "u.zig": "pub fn debug() void {}\n"})

    assert ("debug", None) in _zig_calls(table, "main.zig")


def test_zig_short_call_before_orelse(tmp_path: Path) -> None:
    main = """\
const T = struct {
    fn init() ?T {}
};

fn run() void {
    const t: T = .init() orelse return;
}
"""
    table = _zig_table(tmp_path, {"main.zig": main})

    assert _zig_calls(table, "main.zig") == [("init", "main.zig:T.init")]


def test_zig_short_call_in_return_uses_the_return_type(tmp_path: Path) -> None:
    main = """\
const T = struct {
    fn init() T {}
};

fn make() !T {
    return try .init();
}
"""
    table = _zig_table(tmp_path, {"main.zig": main})

    assert _zig_calls(table, "main.zig") == [("init", "main.zig:T.init")]


def test_zig_standard_library_value_inside_a_function(tmp_path: Path) -> None:
    main = """\
const std = @import("std");

fn run() void {
    const log = std.log.scoped(.server);
    log.debug("start", .{});
}

fn other(log: Logger) void {
    log.debug();
}
"""
    table = _zig_table(tmp_path, {"main.zig": main, "u.zig": "pub fn debug() void {}\n"})

    calls = _zig_calls(table, "main.zig")
    assert calls.count(("debug", "u.zig:debug")) == 1  # only `other`, whose `log` is its own


def test_zig_standard_library_function_returning_a_project_type(tmp_path: Path) -> None:
    main = """\
const std = @import("std");
const Config = @import("Config.zig");

fn run() void {
    const parsed = std.json.parseFromSliceLeaky(Config, gpa, text, .{});
    parsed.validate();
}
"""
    table = _zig_table(tmp_path, {"main.zig": main, "Config.zig": "pub fn validate() void {}\n"})

    assert ("validate", "Config.zig:validate") in _zig_calls(table, "main.zig")


@pytest.mark.parametrize(
    "body",
    [
        "var list: std.ArrayList(u8) = .empty;\n    list.append(1);",
        "const list: ?*std.ArrayList(u8) = null;\n    list.append(1);",
        "var list = try std.ArrayList(u8).initCapacity(gpa, 1);\n    list.append(1);",
        "const list = std.thing() catch return;\n    list.append(1);",
        "const list = std.thing() orelse return;\n    list.append(1);",
        "var list: List = .empty;\n    list.append(1);",
    ],
)
def test_zig_calls_on_standard_library_variables_are_outside_code(
    tmp_path: Path, body: str
) -> None:
    main = f"""\
const std = @import("std");
const List = std.ArrayList(u8);

fn run() void {{
    {body}
}}
"""
    table = _zig_table(tmp_path, {"main.zig": main, "u.zig": "pub fn append() void {}\n"})

    assert ("append", "u.zig:append") not in _zig_calls(table, "main.zig")


def test_zig_calls_on_standard_library_parameters_and_globals(tmp_path: Path) -> None:
    main = """\
const std = @import("std");
const Allocator = std.mem.Allocator;
var list: std.ArrayList(u8) = .empty;

fn run(a: std.mem.Allocator, b: Allocator, own: Own) void {
    a.free(x);
    b.free(x);
    list.free(x);
    own.free(x);
}
"""
    table = _zig_table(tmp_path, {"main.zig": main, "u.zig": "pub fn free() void {}\n"})

    calls = _zig_calls(table, "main.zig")
    assert calls.count(("free", "u.zig:free")) == 1  # only `own`, a type of the project


def test_zig_elements_of_a_standard_library_list_keep_their_calls(tmp_path: Path) -> None:
    main = """\
const std = @import("std");

fn run(items: std.ArrayList(Item)) void {
    items.check();
    items.items[0].check();
}
"""
    table = _zig_table(tmp_path, {"main.zig": main, "u.zig": "pub fn check() void {}\n"})

    assert _zig_calls(table, "main.zig").count(("check", "u.zig:check")) == 1


def test_zig_a_type_from_a_package_does_not_make_a_value_the_projects(tmp_path: Path) -> None:
    main = """\
const std = @import("std");
const gobject = @import("gobject");

fn run() void {
    var value = std.mem.zeroes(gobject.Value);
    value.init();
}
"""
    table = _zig_table(tmp_path, {"main.zig": main, "u.zig": "pub fn init() void {}\n"})

    assert ("init", "u.zig:init") not in _zig_calls(table, "main.zig")


def test_a_bare_import_of_a_stdlib_module_is_pythons_own() -> None:
    defs = [
        DefRow("pkg/logging.py", "setup", "", "function", 1, 2, "p"),
        DefRow("pkg/app.py", "run", "", "function", 1, 2, "p"),
    ]
    imports = [("pkg/app.py", "logging", "logging", "")]
    table = SymbolTable(defs, [], imports)

    assert table._outside("logging", "pkg/app.py") is True


def test_a_stdlib_name_shipped_at_the_repository_root_stays_inside() -> None:
    defs = [
        DefRow("logging.py", "setup", "", "function", 1, 2, "p"),
        DefRow("app.py", "run", "", "function", 1, 2, "p"),
    ]
    imports = [("app.py", "logging", "logging", "")]
    table = SymbolTable(defs, [], imports)

    assert table._outside("logging", "app.py") is False


def test_a_package_of_the_stdlib_name_at_the_root_stays_inside() -> None:
    defs = [
        DefRow("csv/reader.py", "read", "", "function", 1, 2, "p"),
        DefRow("app.py", "run", "", "function", 1, 2, "p"),
    ]
    imports = [("app.py", "csv", "csv", "")]
    table = SymbolTable(defs, [], imports)

    assert table._outside("csv", "app.py") is False


def _js_link(
    tmp_path: Path, files: dict[str, str], app: str, name: str = "renderButton"
) -> str | None:
    """The file that the call to ``name`` in ``src/app.ts`` links to."""
    parser, chunker = TreeSitterParser(), SemanticChunker(merge_tokens=0, min_tokens=1)
    store = SymbolStore("repo", tmp_path)
    facts = []
    for path, source in {**files, "src/app.ts": app}.items():
        parsed = parser.parse_file(path, source, "typescript")
        facts.append(file_symbols(parsed, chunker.chunk_file(parsed)))
    store.replace_files(facts)
    table = store.load()
    target = table.resolve(next(r for r in table.refs if r.file == "src/app.ts" and r.name == name))
    return target.file if target else None


_BUTTON = "export function renderButton(label: string) {\n  return label;\n}\n"
# A second function of the same name, so a call links only when the imports are followed.
_BUTTONS = {"src/ui/button.ts": _BUTTON, "src/legacy/button.ts": _BUTTON}
_USE = "import { renderButton } from './ui';\nexport function main() {\n  renderButton('ok');\n}\n"


@pytest.mark.parametrize(
    "barrel",
    [
        "export * from './button';\n",
        "export { renderButton } from './button';\n",
        "export * from './button.js';\n",
    ],
)
def test_js_call_links_through_a_barrel_file(tmp_path: Path, barrel: str) -> None:
    files = {**_BUTTONS, "src/ui/index.ts": barrel}
    assert _js_link(tmp_path, files, _USE) == "src/ui/button.ts"


@pytest.mark.parametrize(
    ("barrel", "app", "name"),
    [
        (
            "export { renderButton as draw } from './button';\n",
            "import { draw } from './ui';\nexport const main = () => draw('ok');\n",
            "draw",
        ),
        (
            "export * from './button';\n",
            "import { renderButton as rb } from './ui';\nexport const main = () => rb('ok');\n",
            "rb",
        ),
        (
            "export * from './button';\n",
            "import * as ui from './ui';\nexport const main = () => ui.renderButton('ok');\n",
            "renderButton",
        ),
    ],
)
def test_js_barrel_follows_renamed_and_namespace_imports(
    tmp_path: Path, barrel: str, app: str, name: str
) -> None:
    files = {**_BUTTONS, "src/ui/index.ts": barrel}
    assert _js_link(tmp_path, files, app, name) == "src/ui/button.ts"


@pytest.mark.parametrize(
    "barrel",
    [
        "export { default as renderButton } from './button';\n",
        "export { default as renderButton } from './inner';\n",
    ],
)
def test_js_barrel_follows_a_default_export(tmp_path: Path, barrel: str) -> None:
    default = "export default " + _BUTTON.removeprefix("export ")
    files = {
        **_BUTTONS,
        "src/ui/button.ts": default,
        "src/ui/inner.ts": "export { default } from './button';\n",
        "src/ui/index.ts": barrel,
    }
    assert _js_link(tmp_path, files, _USE) == "src/ui/button.ts"


def test_js_barrels_can_re_export_each_other(tmp_path: Path) -> None:
    files = {
        **_BUTTONS,
        "src/ui/index.ts": "export * from './forms';\n",
        "src/ui/forms/index.ts": "export * from '../index';\nexport * from '../button';\n",
    }
    assert _js_link(tmp_path, files, _USE) == "src/ui/button.ts"


def test_js_static_method_of_a_class_behind_a_barrel(tmp_path: Path) -> None:
    widget = "export class Button {\n  static create() {\n    return 1;\n  }\n}\n"
    files = {
        "src/ui/button.ts": widget,
        "src/legacy/button.ts": widget,
        "src/ui/index.ts": "export * from './button';\n",
    }
    app = "import { Button } from './ui';\nexport const main = () => Button.create();\n"
    assert _js_link(tmp_path, files, app, "create") == "src/ui/button.ts"


@pytest.mark.parametrize(
    "barrel",
    [
        # Two files export the name: JavaScript rejects this, so neither is picked.
        "export * from './button';\nexport * from '../legacy/button';\n",
        # `export * as ns` does not pass the names on by themselves.
        "export * as ns from './button';\n",
    ],
)
def test_js_barrel_does_not_guess(tmp_path: Path, barrel: str) -> None:
    files = {**_BUTTONS, "src/ui/index.ts": barrel}
    assert _js_link(tmp_path, files, _USE) is None


def test_js_named_re_export_wins_over_a_private_function_of_the_barrel(tmp_path: Path) -> None:
    barrel = "export { renderButton } from './button';\nfunction renderButton() {}\n"
    files = {**_BUTTONS, "src/ui/index.ts": barrel}
    assert _js_link(tmp_path, files, _USE) == "src/ui/button.ts"
