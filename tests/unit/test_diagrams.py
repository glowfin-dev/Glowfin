"""Living diagrams: finding the definition to draw, call flows and module maps."""

from __future__ import annotations

from pathlib import Path

import pytest

from glowfin.explore.diagrams import (
    AmbiguousTargetError,
    DiagramError,
    call_flow,
    find_definition,
    module_map,
)
from glowfin.ingestion.chunker import SemanticChunker
from glowfin.ingestion.parser import TreeSitterParser
from glowfin.storage.pipeline import file_symbols
from glowfin.storage.symbols import DefRow, SymbolStore, SymbolTable

FILES = {
    "app/main.py": (
        "from app.service import serve\n\ndef main():\n    serve('a')\n    serve('b')\n"
    ),
    "app/service.py": (
        "from app.store import Store\n"
        "from app.util import helper\n"
        "\n"
        "def serve(key):\n"
        "    store = Store()\n"
        "    helper(key)\n"
        "    return store.fetch(key)\n"
    ),
    "app/store.py": (
        "class Store:\n"
        "    def fetch(self, key):\n"
        "        return self._read(key)\n"
        "\n"
        "    def _read(self, key):\n"
        "        return key\n"
    ),
    "app/util.py": "def helper(x):\n    return x\n\n\ndef get(x):\n    return x\n",
    "app/other.py": "def get(x):\n    return x\n",
    "tests/test_service.py": (
        "from app.service import serve\n\n\ndef test_serve():\n    assert serve('k')\n"
    ),
}


@pytest.fixture
def table(tmp_path: Path) -> SymbolTable:
    parser, chunker = TreeSitterParser(), SemanticChunker(merge_tokens=0, min_tokens=1)
    store = SymbolStore("repo", tmp_path)
    facts = []
    for path, source in FILES.items():
        parsed = parser.parse_file(path, source, "python")
        facts.append(file_symbols(parsed, chunker.chunk_file(parsed)))
    store.replace_files(facts)
    return store.load()


def test_finds_definitions_by_name_qualified_name_and_location(table: SymbolTable) -> None:
    assert find_definition(table, "serve").file == "app/service.py"
    assert find_definition(table, "`serve()`").name == "serve"
    assert find_definition(table, "Store.fetch").qualified_name == "Store.fetch"
    # A line inside a method picks the method, not its class.
    assert find_definition(table, "app/store.py:3").qualified_name == "Store.fetch"
    assert find_definition(table, "./app/store.py:1").qualified_name == "Store"


def test_explains_names_it_cannot_draw(table: SymbolTable) -> None:
    with pytest.raises(AmbiguousTargetError) as raised:
        find_definition(table, "get")
    assert {d.file for d in raised.value.candidates} == {"app/util.py", "app/other.py"}
    with pytest.raises(DiagramError, match="No function"):
        find_definition(table, "missing")
    with pytest.raises(DiagramError, match="isn't in the index"):
        find_definition(table, "nowhere.py:3")
    with pytest.raises(DiagramError, match="isn't in the index"):
        find_definition(table, r"C:\shop\cart.py:20")
    with pytest.raises(DiagramError, match="No function, class or method is defined"):
        find_definition(table, "app/util.py:4")  # the blank line between two functions


def test_call_flow_shows_callers_and_callees_two_levels_down(table: SymbolTable) -> None:
    drawing = call_flow(table, find_definition(table, "serve"))
    names = {n.name: n for n in drawing.nodes}
    assert names["serve"].role == "focus"
    assert names["main"].role == "caller"
    assert {"Store", "helper", "Store.fetch", "Store._read"} <= set(names)
    edges = {
        (drawing.node(e.source).name, drawing.node(e.target).name): e.count for e in drawing.edges
    }
    assert edges[("main", "serve")] == 2  # two call sites
    assert ("Store.fetch", "Store._read") in edges  # the second level
    assert "test_serve" not in names
    assert any("1 place in tests" in note for note in drawing.notes)


def test_call_flow_depth_and_fan_out_limits(table: SymbolTable) -> None:
    shallow = call_flow(table, find_definition(table, "serve"), depth=1)
    assert "Store._read" not in {n.name for n in shallow.nodes}
    narrow = call_flow(table, find_definition(table, "serve"), depth=1, fan_out=1)
    assert len([n for n in narrow.nodes if n.role == "callee"]) == 1
    assert narrow.truncated


def test_mermaid_output(table: SymbolTable) -> None:
    drawing = call_flow(table, find_definition(table, "serve"))
    text = drawing.to_mermaid(lambda n: f"https://example.com/{n.file}#L{n.start}")
    assert text.startswith("flowchart LR\n")
    assert '["serve<br/>app/service.py:4"]' in text
    assert "-->|2|" in text
    assert "classDef focus" in text and "class n0 focus" in text
    assert 'click n0 href "https://example.com/app/service.py#L4"' in text
    data = drawing.to_dict()
    assert data["kind"] == "calls" and data["mermaid"].startswith("flowchart")


def test_mermaid_escapes_backticks(tmp_path: Path) -> None:
    source = "fun `parse the header`() {\n    read()\n}\n\nfun read() {}\n"
    parser, chunker = TreeSitterParser(), SemanticChunker(merge_tokens=0, min_tokens=1)
    parsed = parser.parse_file("HeaderTest.kt", source, "kotlin")
    store = SymbolStore("repo", tmp_path)
    store.replace_files([file_symbols(parsed, chunker.chunk_file(parsed))])
    table = store.load()
    text = call_flow(table, find_definition(table, "HeaderTest.kt:1")).to_mermaid()
    assert '["#96;parse the header#96;<br/>HeaderTest.kt:1"]' in text
    assert "`" not in text


def test_module_map_draws_central_code_files_and_their_dependencies(table: SymbolTable) -> None:
    drawing = module_map(table, ["app/service.py", "app/store.py"], limit=10)
    files = [n.file for n in drawing.nodes]
    assert files[:2] == ["app/service.py", "app/store.py"]  # the ranking comes first
    assert "tests/test_service.py" not in files
    pairs = {(drawing.node(e.source).file, drawing.node(e.target).file) for e in drawing.edges}
    assert ("app/main.py", "app/service.py") in pairs
    assert ("app/service.py", "app/store.py") in pairs
    assert 'subgraph g0["app/"]' in drawing.to_mermaid()


def test_module_map_limits_and_folders(table: SymbolTable) -> None:
    small = module_map(table, [], limit=2)
    assert len(small.nodes) == 2 and small.truncated
    assert any("2 most central of" in note for note in small.notes)
    with pytest.raises(DiagramError, match="under lib/"):
        module_map(table, [], prefix="lib")


JAVA = {
    "src/Gson.java": (
        "class Gson {\n"
        "  String toJson(Object src) {\n"
        "    return toJson(src, src.getClass());\n"
        "  }\n"
        "  String toJson(Object src, Class<?> type) {\n"
        "    return newWriter().write(src);\n"
        "  }\n"
        "  Writer newWriter() {\n"
        "    return new Writer();\n"
        "  }\n"
        "}\n"
    ),
    "src/Writer.java": "class Writer {\n  String write(Object o) {\n    return o.toString();\n  }\n}\n",
    "src/TypeAdapter.java": (
        "class TypeAdapter {\n  String toJson(Object src) {\n    return src.toString();\n  }\n}\n"
    ),
    "src/App.java": "class App {\n  void run(Gson gson) {\n    gson.toJson(this);\n  }\n}\n",
}


def test_overloads_are_drawn_as_one_definition(tmp_path: Path) -> None:
    parser, chunker = TreeSitterParser(), SemanticChunker(merge_tokens=0, min_tokens=1)
    store = SymbolStore("repo", tmp_path)
    facts = []
    for path, source in JAVA.items():
        parsed = parser.parse_file(path, source, "java")
        facts.append(file_symbols(parsed, chunker.chunk_file(parsed)))
    store.replace_files(facts)
    java = store.load()

    focus = find_definition(java, "Gson#toJson")
    assert (focus.file, focus.start) == ("src/Gson.java", 2)  # the first overload
    assert find_definition(java, "Gson::toJson") == focus
    drawing = call_flow(java, focus)
    names = {n.name: n for n in drawing.nodes}
    assert names["App.run"].role == "caller"  # `gson.toJson(this)`
    assert "Gson.newWriter" in names  # called from the second overload
    assert "Writer.write" in names
    assert "TypeAdapter.toJson" not in names
    assert any("2 overloads" in note for note in drawing.notes)
    assert not any("Nothing in the index calls it" in note for note in drawing.notes)


def test_a_scala_type_and_its_companion_are_drawn_as_one_definition(tmp_path: Path) -> None:
    parser, chunker = TreeSitterParser(), SemanticChunker(merge_tokens=0, min_tokens=1)
    store = SymbolStore("repo", tmp_path)
    source = (
        "trait Shape\n"
        "object Shape {\n  def apply(n: Int): Shape = build(n)\n}\n"
        "object Maker {\n  def build(n: Int) = n\n}\n"
        "object App {\n  def run() = Shape(1)\n}\n"
    )
    parsed = parser.parse_file("Shape.scala", source, "scala")
    store.replace_files([file_symbols(parsed, chunker.chunk_file(parsed))])
    table = store.load()

    focus = find_definition(table, "Shape")
    assert (focus.kind, focus.start) == ("trait", 1)
    names = {n.name: n.role for n in call_flow(table, focus).nodes}
    assert names["App.run"] == "caller"
    assert "Maker.build" in names  # called from the object


def test_dart_diagram_distinguishes_class_and_unnamed_constructor() -> None:
    cls = DefRow("widget.dart", "Widget", "", "class", 1, 4, None)
    ctor = DefRow("widget.dart", "Widget", "Widget", "constructor", 2, 2, None)
    table = SymbolTable([cls, ctor], [], [])
    assert find_definition(table, "Widget") == cls
    assert find_definition(table, "Widget.Widget") == ctor
