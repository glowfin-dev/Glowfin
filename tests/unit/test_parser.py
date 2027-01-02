"""Unit tests for the tree-sitter parser: definitions, call sites and imports per language."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from glowfin.ingestion.parser import ParsedFile, TreeSitterParser

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


@pytest.fixture
def parser() -> TreeSitterParser:
    return TreeSitterParser()


def _defs(parsed: ParsedFile) -> dict[str, object]:
    return {d.qualified_name: d for d in parsed.walk()}


def test_python_definitions_nest_methods_under_classes(parser: TreeSitterParser) -> None:
    source = (FIXTURES / "sample.py").read_text()
    defs = _defs(parser.parse_file("sample.py", source, "python"))
    assert defs["top_level"].kind == "function"  # type: ignore[attr-defined]
    assert defs["Greeter"].kind == "class"  # type: ignore[attr-defined]
    assert defs["Greeter.greet"].kind == "method"  # type: ignore[attr-defined]
    assert defs["Greeter.__init__"].parent == "Greeter"  # type: ignore[attr-defined]


def test_python_signature_docstring_and_line_span(parser: TreeSitterParser) -> None:
    source = (FIXTURES / "sample.py").read_text()
    lines = source.splitlines()
    defs = _defs(parser.parse_file("sample.py", source, "python"))
    top = defs["top_level"]
    assert top.signature == "def top_level(a: int, b: int) -> int"  # type: ignore[attr-defined]
    assert top.docstring == "Add two integers."  # type: ignore[attr-defined]
    assert lines[top.start_line - 1].lstrip().startswith("def top_level")  # type: ignore[attr-defined]
    assert defs["Greeter"].docstring == "Greets people by name."  # type: ignore[attr-defined]


def test_decorators_and_comments_belong_to_the_definition(parser: TreeSitterParser) -> None:
    source = (
        "import x\n"
        "\n"
        "# Registered as the index route.\n"
        "@router.get('/')\n"
        "def index():\n"
        "    return 1\n"
    )
    (index,) = parser.parse_file("a.py", source, "python").definitions
    assert (index.start_line, index.end_line) == (3, 6)
    assert index.signature == "def index()"


def test_go_doc_comment_and_methods(parser: TreeSitterParser) -> None:
    source = (FIXTURES / "sample.go").read_text()
    defs = _defs(parser.parse_file("sample.go", source, "go"))
    route = defs["handleRoute"]
    assert "processes a single route" in route.docstring  # type: ignore[attr-defined]
    assert route.signature.startswith("func handleRoute(path string)")  # type: ignore[attr-defined]
    # A method is named after the type it is declared on, as in other languages.
    assert defs["Server.Start"].kind == "method"  # type: ignore[attr-defined]
    assert defs["Server"].kind == "type"  # type: ignore[attr-defined]


def test_go_grouped_type_declarations(parser: TreeSitterParser) -> None:
    source = """\
package main

type (
    Store struct { x int }
    Loader interface { Load(x int) error }
    User = string
)

type Cache struct { value int }
"""
    defs = _defs(parser.parse_file("types.go", source, "go"))

    assert {"Store", "Loader", "User", "Cache"} <= defs.keys()

    assert (defs["Store"].start_line, defs["Store"].end_line) == (4, 4)
    assert (defs["Loader"].start_line, defs["Loader"].end_line) == (5, 5)
    assert (defs["User"].start_line, defs["User"].end_line) == (6, 6)

    assert defs["Store"].signature.startswith("Store struct")
    assert defs["Loader"].signature.startswith("Loader interface")
    assert defs["User"].signature.startswith("User =")

    # A standalone type should retain the outer `type` declaration span.
    assert (defs["Cache"].start_line, defs["Cache"].end_line) == (9, 9)
    assert defs["Cache"].signature.startswith("type Cache")


def test_go_versioned_package_imports(parser: TreeSitterParser) -> None:
    source = """\
package main

import (
    "github.com/org/repo/v2"
    "gopkg.in/yaml.v3"
    "k8s.io/api/core/v1"
    "github.com/org/repo/v2/pkg/store"
    custom "github.com/org/other/v3"
)
"""
    parsed = parser.parse_file("imports.go", source, "go")

    assert {(imp.name, imp.module) for imp in parsed.imports} == {
        ("repo", "github.com/org/repo/v2"),
        ("yaml", "gopkg.in/yaml.v3"),
        ("store", "github.com/org/repo/v2/pkg/store"),
        ("custom", "github.com/org/other/v3"),
        ("v1", "k8s.io/api/core/v1"),
    }


def test_tsx_components_and_arrow_functions(parser: TreeSitterParser) -> None:
    source = (
        "/** Shows a badge. */\n"
        "export function Badge({ score }: Props) {\n"
        "  return <span>{format(score)}</span>;\n"
        "}\n"
        "\n"
        "export const Card = ({ a }: P) => {\n"
        "  return <div>{a}</div>;\n"
        "};\n"
    )
    parsed = parser.parse_file("ui/Badge.tsx", source, "typescript")
    defs = _defs(parsed)
    assert defs["Badge"].start_line == 1  # type: ignore[attr-defined]
    assert "Shows a badge" in defs["Badge"].docstring  # type: ignore[attr-defined]
    assert defs["Card"].kind == "function"  # type: ignore[attr-defined]
    assert (defs["Card"].start_line, defs["Card"].end_line) == (6, 8)  # type: ignore[attr-defined]
    assert ("format", "") in {(r.name, r.qualifier) for r in parsed.references}


@pytest.mark.parametrize(("language", "path"), [("javascript", "a.js"), ("typescript", "a.ts")])
def test_functions_written_as_class_fields_are_methods(
    parser: TreeSitterParser, language: str, path: str
) -> None:
    source = (
        "class Button extends Component {\n"
        "  state = {};\n"
        "  static make = () => new Button();\n"
        "  #secret = function () {\n"
        "    return 1;\n"
        "  };\n"
        "  /** Saves the form. */\n"
        "  handleClick = async (event) => {\n"
        "    this.save();\n"
        "  };\n"
        "  render() {\n"
        "    return null;\n"
        "  }\n"
        "}\n"
    )
    parsed = parser.parse_file(path, source, language)
    spans = {d.qualified_name: (d.kind, d.start_line, d.end_line) for d in parsed.walk()}
    assert spans == {
        "Button": ("class", 1, 14),
        "Button.make": ("method", 3, 3),
        "Button.#secret": ("method", 4, 6),
        "Button.handleClick": ("method", 7, 10),  # with its comment; `state` holds no function
        "Button.render": ("method", 11, 13),
    }
    assert "Saves the form" in _defs(parsed)["Button.handleClick"].docstring  # type: ignore[attr-defined]


@pytest.mark.parametrize(("language", "path"), [("javascript", "a.js"), ("typescript", "a.ts")])
def test_class_field_functions_keep_the_calls_around_them(
    parser: TreeSitterParser, language: str, path: str
) -> None:
    source = (
        "class A {\n"
        "  @debounce(100) onA = () => { go(); };\n"
        "  [key()] = () => 1;\n"
        "  onB = () => {\n"
        "    const inner = () => run();\n"
        "  };\n"
        "}\n"
    )
    parsed = parser.parse_file(path, source, language)
    # The decorator and the computed name are calls, as well as the function's own.
    assert {(r.name, r.line) for r in parsed.references} == {
        ("debounce", 2),
        ("go", 2),
        ("key", 3),
        ("run", 5),
    }
    assert "A.onB.inner" in {d.qualified_name for d in parsed.walk()}


def test_call_sites_keep_their_qualifier(parser: TreeSitterParser) -> None:
    source = "def run(self):\n    self.store.get(1)\n    helper()\n    os.path.join('a')\n"
    refs = {
        (r.name, r.qualifier, r.line)
        for r in parser.parse_file("a.py", source, "python").references
    }
    assert ("get", "self.store", 2) in refs
    assert ("helper", "", 3) in refs
    assert ("join", "os.path", 4) in refs


def test_imports_per_language(parser: TreeSitterParser) -> None:
    py = parser.parse_file(
        "a.py", "import os.path\nfrom .models import User as U\nfrom pkg import thing\n", "python"
    )
    assert {(i.name, i.module, i.original) for i in py.imports} == {
        ("os", "os.path", ""),
        ("U", ".models", "User"),
        ("thing", "pkg", "thing"),
    }
    ts = parser.parse_file(
        "a.ts",
        "import ky, {HTTPError as E} from './core/Ky.js';\nimport * as u from 'u';\n",
        "typescript",
    )
    assert {(i.name, i.module, i.original) for i in ts.imports} == {
        ("ky", "./core/Ky.js", "default"),
        ("E", "./core/Ky.js", "HTTPError"),
        ("u", "u", ""),
    }
    go = parser.parse_file(
        "a.go", 'package a\n\nimport (\n\t"fmt"\n\tdoc "github.com/x/y/doc"\n)\n', "go"
    )
    assert {(i.name, i.module) for i in go.imports} == {
        ("fmt", "fmt"),
        ("doc", "github.com/x/y/doc"),
    }


@pytest.mark.parametrize(
    ("language", "path", "source", "expected"),
    [
        ("ruby", "a.rb", "class Foo\n  def greet(n)\n    n\n  end\nend\n", {"Foo", "Foo.greet"}),
        (
            "php",
            "a.php",
            "<?php\nclass Foo {\n  public function greet($n) { return $n; }\n}\n",
            {"Foo", "Foo.greet"},
        ),
        (
            "csharp",
            "a.cs",
            "class Foo {\n  public int Greet(string n) { return 1; }\n}\n",
            {"Foo", "Foo.Greet"},
        ),
        (
            "kotlin",
            "a.kt",
            "class Foo {\n    fun greet(n: String): Int {\n        return 1\n    }\n}\n",
            {"Foo", "Foo.greet"},
        ),
        (
            "swift",
            "a.swift",
            "class Foo {\n  func greet(n: String) -> Int { return 1 }\n}\n",
            {"Foo", "Foo.greet"},
        ),
        ("bash", "a.sh", "deploy() {\n  echo hi\n}\n", {"deploy"}),
        ("rust", "a.rs", "struct S;\nimpl S {\n    fn go(&self) {}\n}\n", {"S", "S.go"}),
        (
            "dart",
            "a.dart",
            "class Foo {\n  int greet(String n) { return 1; }\n}\n",
            {"Foo", "Foo.greet"},
        ),
        (
            "scala",
            "a.scala",
            "class Foo {\n  def greet(n: String): Int = 1\n}\n",
            {"Foo", "Foo.greet"},
        ),
        (
            "perl",
            "a.pl",
            "package Foo;\n\nsub greet {\n    my $name = shift;\n    return helper($name);\n}\n",
            {"Foo", "Foo.greet"},
        ),
        (
            "julia",
            "a.jl",
            "struct Foo\n    name::String\nend\n\nfunction greet(f::Foo)\n    return helper(f.name)\nend\n",
            {"Foo", "greet"},
        ),
    ],
)
def test_more_languages(
    parser: TreeSitterParser, language: str, path: str, source: str, expected: set[str]
) -> None:
    names = set(_defs(parser.parse_file(path, source, language)))
    assert expected <= names


def test_csharp_comments_belong_to_the_definition_below(parser: TreeSitterParser) -> None:
    source = (
        "/// <summary>\n/// Reads a file.\n/// </summary>\n[Obsolete]\npublic class Reader {\n"
        "  /// <summary>Stops.</summary>\n  void Stop() { }\n\n"
        "  /// <summary>Not about Go: a blank line follows.</summary>\n\n  void Go() { }\n}\n"
    )
    defs = _defs(parser.parse_file("a.cs", source, "csharp"))
    assert (defs["Reader"].start_line, defs["Reader"].end_line) == (1, 12)
    assert "Reads a file." in defs["Reader"].docstring
    assert (defs["Reader.Stop"].start_line, defs["Reader.Stop"].end_line) == (6, 7)
    assert "Stops." in defs["Reader.Stop"].docstring
    assert defs["Reader.Go"].start_line == 11 and defs["Reader.Go"].docstring == ""


def test_csharp_calls_after_a_null_check_keep_their_object(parser: TreeSitterParser) -> None:
    source = (
        "class A {\n  void F() {\n    a?.B();\n    a?.b.C();\n    a?.B().C();\n    a?.b?.C();\n"
        "    this.a?.E();\n    a?.B(x.D(), y?.G());\n    H();\n  }\n}\n"
    )
    references = parser.parse_file("a.cs", source, "csharp").references
    assert sorted((r.line, r.qualifier, r.name) for r in references) == [
        (3, "a", "B"),
        (4, "a.b", "C"),
        (5, "a", "B"),
        (5, "a.B()", "C"),
        (6, "a.b", "C"),
        (7, "this.a", "E"),
        (8, "a", "B"),
        (8, "x", "D"),
        (8, "y", "G"),
        (9, "", "H"),
    ]


def test_csharp_code_in_every_branch_of_an_if_is_read(parser: TreeSitterParser) -> None:
    source = (
        "class A {\n#if NET8\n  void F() { a.One(); }\n#elif NET6\n  void G() { b.Two(); }\n"
        "  #else\n  void H() { c.Three(); }\n#endif\n  #region Rest\n  void I() { }\n"
        "  #endregion\n}\n"
    )
    parsed = parser.parse_file("a.cs", source, "csharp")
    lines = {name: d.start_line for name, d in _defs(parsed).items()}
    assert lines == {"A": 1, "A.F": 3, "A.G": 5, "A.H": 7, "A.I": 10}
    assert [(r.line, r.qualifier, r.name) for r in parsed.references] == [
        (3, "a", "One"),
        (5, "b", "Two"),
        (7, "c", "Three"),
    ]


def test_perl_package_subs_and_method_calls(parser: TreeSitterParser) -> None:
    source = """\
package Foo;
use strict;
use warnings;

sub greet {
    my ($self, $name) = @_;
    return helper($name);
}

sub helper {
    my ($name) = @_;
    return uc($name);
}

my $obj = Foo->new;
$obj->greet("Ada");
Foo::helper("x");

1;
"""
    parsed = parser.parse_file("Foo.pm", source, "perl")
    defs = _defs(parsed)

    assert defs["Foo"].kind == "module"  # type: ignore[attr-defined]
    assert defs["Foo.greet"].kind == "function"  # type: ignore[attr-defined]
    assert defs["Foo.greet"].parent == "Foo"  # type: ignore[attr-defined]
    assert defs["Foo.helper"].kind == "function"  # type: ignore[attr-defined]

    references = {(ref.name, ref.qualifier) for ref in parsed.references}
    assert ("helper", "") in references
    assert ("uc", "") in references
    assert ("new", "Foo") in references
    assert ("greet", "obj") in references
    assert ("helper", "Foo") in references


def test_perl_dynamic_method_is_not_a_named_call(parser: TreeSitterParser) -> None:
    parsed = parser.parse_file("Foo.pm", "$self->$handler(1);", "perl")
    assert "handler" not in {ref.name for ref in parsed.references}


def test_perl_nested_package_parenless_call_and_block_scope(parser: TreeSitterParser) -> None:
    source = """\
package Zoo::Dog;

sub greet {
    return helper $name;
}

sub Zoo::Dog::fetch {
    return 1;
}

{ package In; sub inside { return 2; } }

sub outside {
    return 3;
}
"""
    parsed = parser.parse_file("Zoo/Dog.pm", source, "perl")
    defs = _defs(parsed)

    assert defs["Zoo.Dog"].kind == "module"  # one separator everywhere, not `Zoo::Dog`
    assert defs["Zoo.Dog"].name == "Dog"  # stored so searching `Zoo::Dog` finds it
    assert defs["Zoo.Dog"].parent == "Zoo"
    assert defs["Zoo.Dog.greet"].parent == "Zoo.Dog"
    assert defs["Zoo.Dog.fetch"].parent == "Zoo.Dog"
    assert defs["In.inside"].parent == "In"
    # The braced package ends with its block: `outside` is back in `Zoo.Dog`, not `In`.
    assert defs["Zoo.Dog.outside"].parent == "Zoo.Dog"

    references = {(ref.name, ref.qualifier) for ref in parsed.references}
    assert ("helper", "") in references  # `helper $name;` has no parentheses


def test_julia_module_struct_short_form_and_calls(parser: TreeSitterParser) -> None:
    source = """\
module Demo

struct Greeter
    name::String
end

function greet(g::Greeter)
    return helper(g.name)
end

greet(name::String) = helper(name)

helper(name) = uppercase(name)

function main()
    greet(Greeter("Ada"))
end

end
"""
    parsed = parser.parse_file("demo.jl", source, "julia")
    defs = _defs(parsed)

    assert defs["Demo"].kind == "module"  # type: ignore[attr-defined]
    assert defs["Demo.Greeter"].kind == "struct"  # type: ignore[attr-defined]
    assert defs["Demo.Greeter"].parent == "Demo"  # type: ignore[attr-defined]
    assert defs["Demo.helper"].kind == "function"  # type: ignore[attr-defined]
    # Multiple dispatch: two methods named greet are overloads of one name.
    overloads = [d for d in parsed.walk() if d.qualified_name == "Demo.greet"]
    assert len(overloads) == 2
    assert all(d.kind == "function" for d in overloads)

    referenced = {ref.name for ref in parsed.references}
    assert {"helper", "greet", "uppercase"} <= referenced


def test_julia_parametric_primitive_where_and_operator_forms(parser: TreeSitterParser) -> None:
    source = """\
struct Point{T} <: AbstractPoint
    x::T
end

primitive type Handle 64 end

greet(g::Point) where {T} = helper(g)

function +(a::Point, b::Point)
    return a
end

value = 1
"""
    parsed = parser.parse_file("forms.jl", source, "julia")
    defs = _defs(parsed)

    assert defs["Point"].kind == "struct"  # type: ignore[attr-defined]
    assert defs["Handle"].kind == "type"  # type: ignore[attr-defined]
    assert defs["greet"].kind == "function"  # type: ignore[attr-defined]
    assert defs["+"].kind == "function"  # type: ignore[attr-defined]
    assert "value" not in defs  # a plain assignment is not a definition

    referenced = {ref.name for ref in parsed.references}
    assert referenced == {"helper"}  # definition names are not calls to themselves


def test_julia_typed_parametric_operator_and_bodyless_names(parser: TreeSitterParser) -> None:
    source = """\
function measure(x)::Float64
    return x
end

function measure(x)::Float64 where {T}
    return x
end

Foo{T}(x) = Foo(x, 1)

function Base.:+(a::Int, b::Int)
    return a + b
end

Base.:(==)(a::Int, b::Int) = a == b

function declared end

function use_all(x)
    return measure(x) + reset!(x)
end

reset!(x) = x
"""
    parsed = parser.parse_file("names.jl", source, "julia")
    defs = _defs(parsed)

    assert defs["measure"].kind == "function"  # a `::Float64` return type keeps the name
    assert defs["Foo"].kind == "function"
    assert defs["Base.+"].parent == "Base"
    assert all(d.qualified_name == "Base.+" for d in parsed.walk() if d.name == "+")
    assert defs["Base.=="].parent == "Base"  # the operator inside `:(==)` is the name
    assert defs["declared"].kind == "function"  # `function declared(x) end` has no call
    assert defs["reset!"].kind == "function"

    referenced = {ref.name for ref in parsed.references}
    assert "measure" in referenced
    assert "reset!" in referenced  # a trailing `!` is part of the name


def test_julia_docstring_is_attached_to_the_definition_below_it(
    parser: TreeSitterParser,
) -> None:
    source = '"""Measure a value."""\nfunction measure(x)\n    return x\nend\n'
    parsed = parser.parse_file("docs.jl", source, "julia")
    (definition,) = (d for d in parsed.walk() if d.name == "measure")

    assert definition.docstring == "Measure a value."
    assert definition.start_line == 1  # the span starts at the docstring


def test_objective_c_definitions_and_message_sends(parser: TreeSitterParser) -> None:
    source = """\
@protocol Runnable
- (void)run;
@end

@interface Worker : NSObject
- (void)doThing:(id)value withCount:(int)count;
@end

@implementation Worker
- (void)doThing:(id)value withCount:(int)count {
    [self logValue:value];
}

- (void)logValue:(id)value {}
@end

int makeWorker(void) {
    Worker *worker = [Worker new];
    [worker doThing:@"hello" withCount:2];
    return 0;
}
"""
    parsed = parser.parse_file("Worker.m", source, "objc")
    defs = _defs(parsed)

    assert defs["Runnable"].kind == "interface"  # type: ignore[attr-defined]
    assert defs["Runnable.run"].kind == "method"  # type: ignore[attr-defined]
    assert defs["Worker"].kind == "class"  # type: ignore[attr-defined]
    assert defs["Worker.doThing:withCount:"].parent == "Worker"  # type: ignore[attr-defined]
    assert defs["Worker.logValue:"].kind == "method"  # type: ignore[attr-defined]
    assert defs["makeWorker"].kind == "function"  # type: ignore[attr-defined]

    references = {(ref.name, ref.qualifier) for ref in parsed.references}
    assert ("logValue:", "self") in references
    assert ("new", "Worker") in references
    assert ("doThing:withCount:", "worker") in references


def test_objective_c_super_message_is_not_recorded(parser: TreeSitterParser) -> None:
    source = """\
@implementation Worker
- (instancetype)init {
    return [super init];
}
@end
"""
    parsed = parser.parse_file("Worker.m", source, "objc")

    assert not parsed.references


def test_objective_c_nested_alloc_receiver_and_method_doc_comment(
    parser: TreeSitterParser,
) -> None:
    source = """\
@implementation Worker
/// Creates a named worker.
- (instancetype)initWithName:(id)name {
    return [[Worker alloc] initWithName:name];
}
@end
"""
    parsed = parser.parse_file("Worker.m", source, "objc")
    method = next(d for d in parsed.definitions[0].children if d.name == "initWithName:")

    assert method.docstring == "/// Creates a named worker."
    assert method.start_line == 2
    assert ("initWithName:", "Worker") in {
        (reference.name, reference.qualifier) for reference in parsed.references
    }


def test_objective_c_recovered_control_flow_is_not_a_function(
    parser: TreeSitterParser,
) -> None:
    source = """\
else if ([keyPath isEqualToString:NSStringFromSelector(@selector(tasks))]) {
    tasks = uploadTasks;
}
"""

    assert parser.parse_file("Worker.m", source, "objc").definitions == []


def test_unknown_language_has_no_definitions(parser: TreeSitterParser) -> None:
    parsed = parser.parse_file("a.nim", "const x = 1;\n", "nim")
    assert parsed.definitions == []
    assert parsed.lines == ["const x = 1;"]


def test_top_level_constants_and_variables_are_named() -> None:
    parser = TreeSitterParser()

    def names(path: str, source: str, language: str) -> list[tuple[int, str]]:
        return parser.parse_file(path, source, language).module_names

    go = 'package x\nvar (\n\tA = 1\n\tB, C int\n)\nconst D = "x"\nfunc F() { var local = 1 }\n'
    assert names("a.go", go, "go") == [(3, "A"), (4, "B"), (4, "C"), (6, "D")]
    py = "X = 1\nY: int = 2\na, b = 1, 2\ndef f():\n    q = 1\n"
    assert names("a.py", py, "python") == [(1, "X"), (2, "Y"), (3, "a"), (3, "b")]
    ts = "export const A = 1;\nlet b = 2, c = 3;\nfunction g() { const inner = 1; }\n"
    assert names("a.ts", ts, "typescript") == [(1, "A"), (2, "b"), (2, "c")]
    assert names("a.rs", 'const A: u32 = 1;\nstatic B: &str = "x";\n', "rust") == [
        (1, "A"),
        (2, "B"),
    ]
    assert names("a.c", "#define MAX 10\n#define SQ(x) ((x)*(x))\n", "c") == [(1, "MAX"), (2, "SQ")]


def test_java_enum_constants_with_bodies_own_their_methods(parser: TreeSitterParser) -> None:
    source = """\
public enum Policy {
  PLAIN,
  DOUBLE {
    @Override public Number read(String s) { return Double.parseDouble(s); }
  },
  LONG(1) {
    @Override public Number read(String s) { return Long.parseLong(s); }
  };

  Policy() {}
  Policy(int x) {}
  public abstract Number read(String s);
}
"""
    defs = _defs(parser.parse_file("Policy.java", source, "java"))
    assert {"Policy.DOUBLE.read", "Policy.LONG.read", "Policy.read"} <= set(defs)
    assert defs["Policy.DOUBLE"].kind == "constant"  # type: ignore[attr-defined]
    assert "Policy.PLAIN" not in defs  # a plain constant isn't a definition


def test_rust_impls_are_named_by_the_implementing_type(parser: TreeSitterParser) -> None:
    source = """\
struct Printer<W> { w: W }
impl<W: Write> Printer<W> {
    fn write_line(&mut self) {}
}
impl fmt::Display for Printer<u8> {
    fn fmt(&self, f: &mut fmt::Formatter) -> fmt::Result { Ok(()) }
}
impl<'a> From<&'a str> for crate::path::Name<'a> {
    fn from(s: &'a str) -> Self { todo!() }
}
impl Trait for &'static [u8] {
    fn go(&self) {}
}
"""
    names = set(_defs(parser.parse_file("a.rs", source, "rust")))
    assert {"Printer.write_line", "Printer.fmt", "Name.from"} <= names
    assert not any(n.startswith(("<anonymous>", "Display", "From")) for n in names)


def test_ocaml_definitions_and_calls(parser: TreeSitterParser) -> None:
    source = """\
open Util
(** Counts down. *)
let rec even = function
  | 0 -> true
  | n -> odd (n - 1)
and odd n = even (n - 1)
let limit = 5
let apply f x =
  let loop y = f y in
  loop x |> Files.save ~mode:1
module Inner = struct
  let run' : int -> int = fun x -> apply succ x
end
type t = A | B
let () = print_int @@ even limit
"""
    parsed = parser.parse_file("a.ml", source, "ocaml")
    spans = {d.qualified_name: (d.kind, d.start_line, d.end_line) for d in parsed.walk()}
    assert spans == {
        "even": ("function", 2, 5),  # with its comment; its cases are one definition
        "odd": ("function", 6, 6),
        "apply": ("function", 8, 10),  # `loop` is local to it
        "Inner": ("module", 11, 13),
        "Inner.run'": ("function", 12, 12),
        "t": ("type", 14, 14),
    }
    calls = {(r.qualifier, r.name) for r in parsed.references}
    assert calls == {("", "odd"), ("", "even"), ("Files", "save"), ("", "apply"), ("", "print_int")}
    assert [(i.name, i.start, i.end) for i in parsed.imports] == [("Util", 1, 16)]

    interface = parser.parse_file("a.mli", "val save : int -> unit\ntype t\n", "ocaml")
    assert set(_defs(interface)) == {"t"}
    assert interface.module_names == [(1, "save")]


@pytest.mark.parametrize(
    ("source", "called"),
    [
        ("let f (x : run) = run x", True),  # a type
        ("let f ~run:x = run x", True),  # a label
        ("let f ?(x = run 1) = x", True),  # a default
        ("let f x = let run = run x in x", True),  # the one outside
        ("module F () = struct let f x = run x end", True),
        ("let f ?(run = g) x = run x", False),
        ("let f {run} x = run x", False),
        ("let f x = let a = 1 and run = g in run x", False),
        ("let f x = let rec run y = run y in x", False),
        ("let f = function Some {at = run} -> run 1 | None -> ()", False),
        ("module F (M : S) = struct let f x = M.run x end", False),
        ("let f (module M : S) x = M.run x", False),
        ("let f x = let module M = N in M.run x", False),
    ],
)
def test_ocaml_calls_to_local_names_are_left_out(
    parser: TreeSitterParser, source: str, called: bool
) -> None:
    parsed = parser.parse_file("a.ml", source, "ocaml")
    assert ("run" in {r.name for r in parsed.references}) is called


def test_lua_definitions_and_calls(parser: TreeSitterParser) -> None:
    source = """\
local M = {}
--- Adds up.
function M.sum(a, b)
  return a + b
end
function M.Inner.new() end
function M:reset()
  M.sum(1, 2)
  M.Inner.new()
  self:clear()
  helper()
end
M.setup = function(opts)
  M:reset()
  M.inner = function() end
  flush()
end
local trace = function() end
"""
    parsed = parser.parse_file("a.lua", source, "lua")
    spans = {d.qualified_name: (d.kind, d.start_line, d.end_line) for d in parsed.walk()}
    assert spans == {
        "M.sum": ("function", 2, 5),  # with its comment
        "M.Inner.new": ("function", 6, 6),
        "M.reset": ("method", 7, 12),
        "M.setup": ("function", 13, 17),  # a function bound to a name
        "M.inner": ("function", 15, 15),  # the body around it is not one
        "trace": ("function", 18, 18),
    }
    signatures = {name: d.signature for name, d in _defs(parsed).items()}
    assert signatures["M.sum"] == "function M.sum(a, b)"
    assert signatures["M.setup"] == "M.setup = function(opts)"
    calls = {(r.qualifier, r.name) for r in parsed.references}
    assert calls == {
        ("M", "sum"),
        ("M.Inner", "new"),
        ("self", "clear"),
        ("", "helper"),
        ("M", "reset"),
        ("", "flush"),
    }


def test_lua_table_functions_in_a_function_use_their_own_table(parser: TreeSitterParser) -> None:
    source = """\
local M = {}
M.setup = function(opts)
  M.inner = function() end
end
function M.outer()
  function M.other() end
end
"""
    parsed = parser.parse_file("b.lua", source, "lua")
    names = {d.qualified_name for d in parsed.walk()}
    assert names == {"M.setup", "M.inner", "M.outer", "M.other"}


@pytest.mark.parametrize(
    "source",
    [
        "a, b = function() end, 1",  # one of several names nothing
        "t[1] = function() end",  # nor does a computed key
        "x = print",  # or a function that isn't written here
    ],
)
def test_lua_function_values_that_name_nothing_are_left_out(
    parser: TreeSitterParser, source: str
) -> None:
    assert parser.parse_file("a.lua", source, "lua").definitions == []


def test_lua_require_binds_the_local_name(parser: TreeSitterParser) -> None:
    source = """\
local util = require("app.util")
local short = require "app.short"
local other = require('app.other')
local a, b = require("app.util"), 1
require("bare")
local name = "app.util"
local dynamic = require(name)
function setup()
  local inner = require("app.inner")
end
local helpers = require "spec/upgrade_helpers"
local rel = require("./lib/local_util")
"""
    parsed = parser.parse_file("a.lua", source, "lua")
    assert [(i.name, i.module) for i in parsed.imports] == [
        ("util", "app.util"),
        ("short", "app.short"),
        ("other", "app.other"),
        ("inner", "app.inner"),
        ("helpers", "spec.upgrade_helpers"),  # modules named by path keep their file
        ("rel", "lib.local_util"),
    ]
    # A recorded require is an import, not a call; the other forms stay calls.
    assert {r.line for r in parsed.references if r.name == "require"} == {4, 5, 7}


def test_elixir_definitions_and_calls(parser: TreeSitterParser) -> None:
    source = """\
# Greets users.
defmodule MyApp.Greeter do
  alias MyApp.Util

  def greet(name) do
    message = Util.format(name)
    helper(message)
    IO.puts(message)
  end

  defp helper(value) when is_binary(value) do
    String.trim(value)
  end

  def short(name), do: greet(name)

  defmodule Nested do
    defmacro shout(x) do
      quote do
        unquote(x)
      end
    end
  end
end

defprotocol Size do
  def size(data)
end

defimpl Size, for: User do
  def size(user), do: 1
end
"""
    parsed = parser.parse_file("greeter.ex", source, "elixir")
    spans = {d.qualified_name: (d.kind, d.start_line, d.end_line) for d in parsed.walk()}
    assert spans == {
        "MyApp.Greeter": ("module", 1, 24),  # with its comment
        "MyApp.Greeter.greet": ("function", 5, 9),
        "MyApp.Greeter.helper": ("function", 11, 13),
        "MyApp.Greeter.short": ("function", 15, 15),
        "MyApp.Greeter.Nested": ("module", 17, 23),
        "MyApp.Greeter.Nested.shout": ("macro", 18, 22),
        "Size": ("interface", 26, 28),
        "Size.size": ("function", 27, 27),
        "Size.User": ("impl", 30, 32),
        "Size.User.size": ("function", 31, 31),
    }
    defs = _defs(parsed)
    assert defs["MyApp.Greeter.greet"].parent == "MyApp.Greeter"  # type: ignore[attr-defined]
    assert defs["MyApp.Greeter.short"].signature == "def short(name), do: greet(name)"  # type: ignore[attr-defined]
    calls = {(r.qualifier, r.name) for r in parsed.references}
    assert calls == {
        ("Util", "format"),
        ("", "helper"),
        ("IO", "puts"),
        ("String", "trim"),
        ("", "greet"),
    }


def test_elixir_predicate_and_bang_calls_are_recorded(parser: TreeSitterParser) -> None:
    source = """\
defmodule MyApp.Valid do
  def valid?(value), do: value

  def run(value) do
    valid?(value)
    String.valid?(value)
    save!(value)
  end

  def save!(value), do: value
end
"""
    parsed = parser.parse_file("valid.ex", source, "elixir")
    names = {d.qualified_name for d in parsed.walk()}
    assert "MyApp.Valid.valid?" in names
    assert "MyApp.Valid.save!" in names
    calls = {(r.qualifier, r.name) for r in parsed.references}
    assert calls == {("", "valid?"), ("String", "valid?"), ("", "save!")}


def test_elixir_dot_calls_without_parentheses_need_a_module(
    parser: TreeSitterParser,
) -> None:
    source = """\
defmodule MyApp.Mail do
  def run(user) do
    user.email
    __MODULE__.helper
    MyApp.Mail.helper
    user.email()
  end

  def helper(value), do: value
end
"""
    parsed = parser.parse_file("mail.ex", source, "elixir")
    calls = [(r.qualifier, r.name) for r in parsed.references]
    assert ("__MODULE__", "helper") in calls
    assert ("MyApp.Mail", "helper") in calls
    assert calls.count(("user", "email")) == 1


def test_elixir_captures_and_multiline_signatures(parser: TreeSitterParser) -> None:
    source = """\
defmodule MyApp.Capture do
  def run(list) do
    Enum.map(list, &format/1)
    Enum.map(list, &Util.run/1)
    &local/0
  end

  def format(value), do: value

  def greet(
        name,
        greeting \\\\ "hi"
      ) do
    {name, greeting}
  end
end
"""
    parsed = parser.parse_file("capture.ex", source, "elixir")
    calls = [(r.qualifier, r.name) for r in parsed.references]
    assert ("", "format") in calls
    assert ("Util", "run") in calls
    assert ("", "local") in calls
    signature = _defs(parsed)["MyApp.Capture.greet"].signature  # type: ignore[attr-defined]
    assert signature == 'def greet(name, greeting \\\\ "hi") do'


def test_elixir_module_names_docs_and_imports(parser: TreeSitterParser) -> None:
    source = """\
# Greets users.
defmodule MyApp.Greeter do
  @moduledoc \"\"\"
  Greets people in the app.
  \"\"\"

  alias MyApp.Util
  alias MyApp.Other, as: O
  alias MyApp.{Alpha, Beta}
  alias MyApp.Deep.{One, Two}
  import MyApp.Helpers
  import MyApp.Only, only: [format: 1, parse: 2]

  @doc \"\"\"
  Formats a greeting.
  \"\"\"
  @spec greet(String.t()) :: String.t()
  def greet(name), do: name

  @doc false
  def hidden(value), do: value
end
"""
    parsed = parser.parse_file("greeter.ex", source, "elixir")
    defs = _defs(parsed)
    greeter = defs["MyApp.Greeter"]
    assert (greeter.name, greeter.parent) == ("Greeter", "MyApp")  # type: ignore[attr-defined]
    assert "Greets users." in greeter.docstring  # type: ignore[attr-defined]
    assert "Greets people in the app." in greeter.docstring  # type: ignore[attr-defined]
    assert defs["MyApp.Greeter.greet"].docstring == "Formats a greeting."  # type: ignore[attr-defined]
    assert defs["MyApp.Greeter.hidden"].docstring == ""  # type: ignore[attr-defined]
    assert [(i.name, i.module, i.original) for i in parsed.imports] == [
        ("Util", "MyApp.Util", ""),
        ("O", "MyApp.Other", ""),
        ("Alpha", "MyApp.Alpha", ""),
        ("Beta", "MyApp.Beta", ""),
        ("One", "MyApp.Deep.One", ""),
        ("Two", "MyApp.Deep.Two", ""),
        ("MyApp.Helpers", "MyApp.Helpers", "*"),
        ("format", "MyApp.Only", "format"),
        ("parse", "MyApp.Only", "parse"),
    ]


def test_elixir_sigil_docstrings(parser: TreeSitterParser) -> None:
    source = """\
defmodule MyApp.Greeter do
  @moduledoc ~S\"\"\"
  Greets people in the app.
  \"\"\"

  @doc ~S\"\"\"
  Formats a greeting.
  \"\"\"
  def greet(name), do: name
end
"""
    defs = _defs(parser.parse_file("greeter.ex", source, "elixir"))
    assert "Greets people in the app." in defs["MyApp.Greeter"].docstring  # type: ignore[attr-defined]
    assert defs["MyApp.Greeter.greet"].docstring == "Formats a greeting."  # type: ignore[attr-defined]


def test_solidity_definitions_and_calls(parser: TreeSitterParser) -> None:
    source = """\
/// Holds tokens.
contract Vault is Base(1) {
    IERC20 token;
    event Sent(address to);
    error Empty();
    struct Item { uint256 id; }
    modifier only() { _check(); _; }
    constructor() Owned(msg.sender) {}
    function pay(Pool pool, address a) external only returns (uint256) {
        if (a == address(0)) revert Empty();
        token.transfer(a, 1);
        pool.lock{value: 1}(a);
        (Item memory item, Pool other) = find();
        other.lock(a);
        IERC20(a).approve(a, 1);
        SafeMath.add(1, 2);
        new Pool(a);
        emit Sent(a);
    }
    receive() external payable {}
}
interface IERC20 { function transfer(address to, uint256 n) external; }
library SafeMath {}
function free() {}
"""
    parsed = parser.parse_file("Vault.sol", source, "solidity")
    assert [(d.qualified_name, d.kind, d.start_line) for d in parsed.walk()] == [
        ("Vault", "class", 1),
        ("Vault.Sent", "type", 4),
        ("Vault.Empty", "type", 5),
        ("Vault.Item", "struct", 6),
        ("Vault.only", "method", 7),
        ("Vault.constructor", "constructor", 8),
        ("Vault.pay", "method", 9),
        ("Vault.receive", "method", 20),
        ("IERC20", "interface", 22),
        ("IERC20.transfer", "method", 22),
        ("SafeMath", "class", 23),
        ("free", "function", 24),
    ]
    assert [(r.qualifier, r.name) for r in parsed.references] == [
        ("", "_check"),
        ("", "Owned"),
        ("", "only"),
        ("", "Empty"),
        ("IERC20", "transfer"),  # a variable is recorded as its type
        ("Pool", "lock"),
        ("", "find"),
        ("Pool", "lock"),
        ("IERC20", "approve"),
        ("", "IERC20"),
        ("SafeMath", "add"),
        ("", "Pool"),
        ("", "Sent"),
    ]


def test_dart_object_creation_and_cascades(parser: TreeSitterParser) -> None:
    source = """void build() {
  const Text('x');
  new Foo();
  Foo<int>.named();
  const ui.Card<String>.small();
  widget.controller..addListener(cb)..dispose();
}
"""
    parsed = parser.parse_file("widget.dart", source, "dart")
    assert [(r.name, r.qualifier) for r in parsed.references] == [
        ("Text", ""),
        ("Foo", ""),
        ("named", "Foo"),
        ("small", "ui.Card"),
        ("addListener", "widget.controller"),
        ("dispose", "widget.controller"),
    ]


def test_dart_initializer_calls(parser: TreeSitterParser) -> None:
    source = """class Foo extends Base {
  Foo() : _c = Controller(), super(key: k);
  Foo.named() : _c = Other(), super.named() { run(); }
}
"""
    parsed = parser.parse_file("foo.dart", source, "dart")
    assert [(r.name, r.qualifier) for r in parsed.references] == [
        ("Controller", ""),
        ("super", ""),
        ("Other", ""),
        ("named", "super"),
        ("run", ""),
    ]


def test_dart_receiver_preserves_string_whitespace(parser: TreeSitterParser) -> None:
    source = """void f() {
  'hello world'.split(' ');
  (value ?? "a  b").trim();
  'a b'..toUpperCase();
}
"""
    parsed = parser.parse_file("foo.dart", source, "dart")
    assert [(r.name, r.qualifier) for r in parsed.references] == [
        ("split", "'hello world'"),
        ("trim", '(value ?? "a  b")'),
        ("toUpperCase", "'a b'"),
    ]


def test_dart_expression_receivers(parser: TreeSitterParser) -> None:
    source = "void f() { 'a,b'.split(','); this.refresh(); (a ?? b).start(); }"
    parsed = parser.parse_file("foo.dart", source, "dart")
    assert [(r.name, r.qualifier) for r in parsed.references] == [
        ("split", "'a,b'"),
        ("refresh", "this"),
        ("start", "(a??b)"),
    ]


def test_dart_definitions_and_calls(parser: TreeSitterParser) -> None:
    source = """\
class MyWidget {
  final String name;
  MyWidget(this.name);

  void greet() {
    print(name);
  }
}

void helper() {}

void main() {
  var w = MyWidget('hi');
  w.greet();
  helper();
}
"""
    parsed = parser.parse_file("app.dart", source, "dart")
    defs = _defs(parsed)
    assert {"MyWidget", "MyWidget.MyWidget", "MyWidget.greet", "helper", "main"} <= set(defs)
    refs = {(r.name, r.qualifier) for r in parsed.references}
    assert {("print", ""), ("MyWidget", ""), ("greet", "w"), ("helper", "")} <= refs


def test_dart_constructors_factories_and_operators(parser: TreeSitterParser) -> None:
    source = """\
class Foo {
  Foo() {}
  Foo.named() {}
  factory Foo.make() => Foo();
  Foo operator +(Foo other) => this;
}
"""
    parsed = parser.parse_file("foo.dart", source, "dart")
    defs = set(_defs(parsed))
    assert {
        "Foo",
        "Foo.Foo",
        "Foo.named",
        "Foo.make",
        "Foo.operator+",
    } <= defs


def test_dart_const_and_redirecting_constructors(parser: TreeSitterParser) -> None:
    source = """class Foo {
  const Foo({super.key});
  const Foo.named();
  factory Foo.make() = _Foo.other;
}
class Bar {
  factory Bar() = _Bar;
}
"""
    parsed = parser.parse_file("foo.dart", source, "dart")
    assert [(d.name, d.kind) for cls in parsed.definitions for d in cls.children] == [
        ("Foo", "constructor"),
        ("named", "constructor"),
        ("make", "constructor"),
        ("Bar", "constructor"),
    ]


def test_dart_extension_type_parent(parser: TreeSitterParser) -> None:
    source = "extension type UserId(int value) { int getValue() => value; }"
    parsed = parser.parse_file("id.dart", source, "dart")
    assert set(_defs(parsed)) == {"UserId", "UserId.getValue"}
    assert parsed.definitions[0].children[0].parent == "UserId"


@pytest.mark.parametrize("signature", ["const Foo();", "factory Foo() = _Foo;", "Foo();"])
def test_dart_constructor_metadata(parser: TreeSitterParser, signature: str) -> None:
    source = f"""class Foo {{
  /// Creates a Foo.
  @deprecated
  // ignore: test
  {signature}
}}
"""
    parsed = parser.parse_file("foo.dart", source, "dart")
    constructor = parsed.definitions[0].children[0]
    assert constructor.start_line == 2
    assert constructor.docstring == "Creates a Foo."


def test_dart_line_comments_between_metadata(parser: TreeSitterParser) -> None:
    source = """class Foo {
  /// Builds a widget.
  // ignore: unnecessary_overrides
  @override
  // ignore: other
  void build() {}
  @override
  // ignore: other
  void unrelated() {}
}
"""
    parsed = parser.parse_file("foo.dart", source, "dart")
    build, unrelated = parsed.definitions[0].children
    assert build.start_line == 2
    assert build.docstring == "Builds a widget."
    assert unrelated.start_line == 7


def test_dart_chained_call_receiver(parser: TreeSitterParser) -> None:
    source = """\
void bar() {
  widget.controller.dispose();
}
"""
    parsed = parser.parse_file("chain.dart", source, "dart")
    refs = {(r.name, r.qualifier) for r in parsed.references}
    assert ("dispose", "widget.controller") in refs


def test_dart_mixins_enums_and_extensions(parser: TreeSitterParser) -> None:
    source = """\
mixin MyMixin {
  void m() {}
}

enum MyEnum {
  a,
  b;
  void e() {}
}

extension MyExt on int {
  void x() {}
}
"""
    parsed = parser.parse_file("containers.dart", source, "dart")
    defs = set(_defs(parsed))
    assert {"MyMixin", "MyMixin.m", "MyEnum", "MyEnum.e", "MyExt", "MyExt.x"} <= defs


def test_dart_imports(parser: TreeSitterParser) -> None:
    source = """\
import 'dart:math' as math;
import 'package:foo/bar.dart';
"""
    parsed = parser.parse_file("imports.dart", source, "dart")
    imports = {(imp.name, imp.module) for imp in parsed.imports}
    assert {("math", "dart:math"), ("package:foo/bar.dart", "package:foo/bar.dart")} <= imports


def test_dart_doc_comments_and_annotations(parser: TreeSitterParser) -> None:
    source = """\
/// A widget doc.
@override
class Foo {}
"""
    parsed = parser.parse_file("doc.dart", source, "dart")
    foo = next(d for d in parsed.definitions if d.name == "Foo")
    assert foo.start_line == 1
    assert "A widget doc." in foo.docstring


def test_dart_method_doc_comment_and_override() -> None:
    source = """class MyWidget extends Widget {
  /// Builds the widget tree.
  @override
  void build() {}
}
"""
    parsed = TreeSitterParser().parse_file("lib/widget.dart", source, "dart")
    cls = parsed.definitions[0]
    method = cls.children[0]

    assert method.name == "build"
    assert method.kind == "method"
    assert method.start_line == 2
    assert "Builds the widget tree." in method.docstring


def test_dart_export_conditional_and_deferred_imports(parser: TreeSitterParser) -> None:
    source = """export 'src/widget.dart';
import 'a.dart' if (dart.library.io) 'b.dart' as platform;
import 'lazy.dart' deferred as lazy;
"""
    parsed = parser.parse_file("app.dart", source, "dart")
    assert [(i.name, i.module) for i in parsed.imports] == [
        ("export src/widget.dart", "src/widget.dart"),
        ("platform", "a.dart"),
        ("lazy", "lazy.dart"),
    ]


@pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["lf", "crlf"])
@pytest.mark.parametrize(
    ("attribute", "item"),
    [("#[derive(Debug, Clone)]", "pub struct Retry;"), ("#[inline]", "pub fn retry() {}")],
    ids=["derive", "inline"],
)
def test_rust_line_doc_comments_belong_to_the_definition(
    parser: TreeSitterParser, newline: str, attribute: str, item: str
) -> None:
    lines = ["use a::b;", "", "/// Retries.", "///", "/// Backs off.", attribute, item, ""]
    (retry,) = parser.parse_file("a.rs", newline.join(lines), "rust").definitions
    assert (retry.start_line, retry.end_line) == (3, 7)
    assert retry.docstring == "/// Retries.\n///\n/// Backs off."


def test_rust_doc_comments_on_functions_and_methods(parser: TreeSitterParser) -> None:
    source = """\
use std::time::Duration;

/// Retries a request with backoff.
///
/// Gives up after `max` tries.
pub fn retry(max: u32) -> u32 { max }

struct Client;

impl Client {
    /// Sends one request.
    #[must_use]
    pub fn send(&self) -> u32 { 1 }
}
"""
    defs = _defs(parser.parse_file("a.rs", source, "rust"))
    retry, send = defs["retry"], defs["Client.send"]
    assert (retry.start_line, retry.end_line) == (3, 6)  # type: ignore[attr-defined]
    assert retry.docstring.startswith("/// Retries a request with backoff.")  # type: ignore[attr-defined]
    assert (send.start_line, send.end_line) == (11, 13)  # type: ignore[attr-defined]
    assert send.docstring == "/// Sends one request."  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    "comment", ["//! About this.", "/*! About this. */"], ids=["line", "block"]
)
@pytest.mark.parametrize(
    "template", ["{}\nfn f() {{}}\n", "mod x {{\n{}\nfn f() {{}}\n}}\n"], ids=["file", "mod"]
)
def test_rust_inner_doc_comments_are_never_attached(
    parser: TreeSitterParser, template: str, comment: str
) -> None:
    source = template.format(comment)
    f = next(d for d in parser.parse_file("a.rs", source, "rust").walk() if d.name == "f")
    assert f.start_line == source.splitlines().index("fn f() {}") + 1
    assert f.docstring == ""


def test_rust_inner_doc_comment_above_an_item_doc(parser: TreeSitterParser) -> None:
    source = "//! About the file.\n/// About f.\nfn f() {}\n"
    (f,) = parser.parse_file("a.rs", source, "rust").definitions
    assert (f.start_line, f.docstring) == (2, "/// About f.")


def test_rust_blank_line_detaches_a_line_doc_comment(parser: TreeSitterParser) -> None:
    (f,) = parser.parse_file("a.rs", "/// Stray.\n\nfn f() {}\n", "rust").definitions
    assert (f.start_line, f.docstring) == (3, "")


@pytest.mark.parametrize("comment", ["// Note.", "/** Note. */"], ids=["plain", "block"])
def test_rust_other_comments_stay_attached(parser: TreeSitterParser, comment: str) -> None:
    (f,) = parser.parse_file("a.rs", f"{comment}\nfn f() {{}}\n", "rust").definitions
    assert (f.start_line, f.docstring) == (1, comment)


def test_scala_definitions(parser: TreeSitterParser) -> None:
    source = """\
package shapes

/** A shape. */
sealed trait Shape {
  type Unit
  def area: Double
}

@deprecated
case class Square(side: Double) extends Shape {
  def this() = this(1)
  def area: Double = side * side
}

object Square {
  def unit(): Square = new Square(1)
}

package object syntax {
  def show(s: Shape): String = s.toString
}
"""
    parsed = parser.parse_file("Shape.scala", source, "scala")
    assert [(d.qualified_name, d.kind) for d in parsed.walk()] == [
        ("Shape", "trait"),
        ("Shape.Unit", "type"),
        ("Shape.area", "method"),
        ("Square", "class"),
        ("Square.this", "constructor"),
        ("Square.area", "method"),
        ("Square", "class"),
        ("Square.unit", "method"),
        ("syntax", "module"),
        ("syntax.show", "function"),
    ]
    shape, square = parsed.definitions[:2]
    assert (shape.start_line, shape.end_line) == (3, 7)
    assert shape.docstring == "/** A shape. */"
    assert shape.signature == "sealed trait Shape"
    assert (square.start_line, square.end_line) == (9, 13)


def test_scala_3_definitions_end_at_their_last_line(parser: TreeSitterParser) -> None:
    source = """\
enum Colour:
  case Red, Green
  def hex: String = "#000"

given ordering: Ordering[Colour] with
  def compare(a: Colour, b: Colour): Int =
    0

given Show[Colour] with
  def show(c: Colour): String = c.hex

extension (c: Colour)
  def dark: Boolean = true


def last(): Int =
  1
"""
    parsed = parser.parse_file("Colour.scala", source, "scala")
    assert [(d.qualified_name, d.kind, d.start_line, d.end_line) for d in parsed.walk()] == [
        ("Colour", "enum", 1, 3),
        ("Colour.hex", "method", 3, 3),
        ("ordering", "class", 5, 7),
        ("ordering.compare", "method", 6, 7),
        ("show", "function", 10, 10),
        ("dark", "function", 13, 13),
        ("last", "function", 16, 17),
    ]


def test_scala_comments_without_braces_belong_to_the_definition_below(
    parser: TreeSitterParser,
) -> None:
    source = """\
object Foo:
  def a(x: Int): Int =
    x + 1
    // the end of a
  // about b
  /** More on b. */
  @inline
  def b(x: Int): Int =
    x + 2

  // a section

  // about Inner
  object Inner:
    def deep =
      3
  // about c
  def c = {
    4
    /* in c */ }
  def d =
    5

// about Bar
class Bar:
  val size =
    6
  // about e
  def e = 7
"""
    parsed = parser.parse_file("Foo.scala", source, "scala")
    found = [(d.qualified_name, d.start_line, d.end_line, d.docstring) for d in parsed.walk()]
    assert found == [
        ("Foo", 1, 22, ""),
        ("Foo.a", 2, 4, ""),
        ("Foo.b", 5, 9, "// about b\n/** More on b. */"),
        ("Foo.Inner", 13, 16, "// about Inner"),
        ("Foo.Inner.deep", 15, 16, ""),
        ("Foo.c", 17, 20, "// about c"),
        ("Foo.d", 21, 22, ""),
        ("Bar", 24, 29, "// about Bar"),
        ("Bar.e", 28, 29, "// about e"),
    ]


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("helper(1)", [("helper", "")]),
        ("helper[Int](1)", [("helper", "")]),
        ("a.b.run(1)", [("run", "a.b")]),
        ("a.run[b.C](1)", [("run", "a")]),
        ("xs.fold(0)(f)", [("fold", "xs")]),
        ("xs.map { x => x }", [("map", "xs")]),
        ("xs foreach show", [("foreach", "xs")]),
        ("1 + 2", []),
        ("new Foo", [("Foo", "")]),
        ("new Foo[Int](1) { }", [("Foo", "")]),
        ("new a.b.Foo[Int](1) with Bar", [("Foo", "a.b")]),
        ("new { val x = 1 }", []),
        ("this(1)", []),
        ("this.run()", [("run", "this")]),
    ],
)
def test_scala_calls(parser: TreeSitterParser, code: str, expected: list[tuple[str, str]]) -> None:
    parsed = parser.parse_file("a.scala", f"def f = {{\n  {code}\n}}\n", "scala")
    assert [(r.name, r.qualifier) for r in parsed.references] == expected


def test_scala_calls_in_a_chain_keep_their_own_lines(parser: TreeSitterParser) -> None:
    source = "def f = a\n  .first()\n  // then\n  .second()\n"
    parsed = parser.parse_file("a.scala", source, "scala")
    assert {(r.name, r.line) for r in parsed.references} == {("first", 2), ("second", 4)}


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("import a.b.Foo", [("Foo", "a.b", "Foo")]),
        ("import a.Foo, b.Bar", [("Foo", "a", "Foo"), ("Bar", "b", "Bar")]),
        ("import a.{Foo, Bar => Baz}", [("Foo", "a", "Foo"), ("Baz", "a", "Bar")]),
        ("import a.Foo as Bar", [("Bar", "a", "Foo")]),
        ("import _root_.a.Foo", [("Foo", "a", "Foo")]),
        ("import a.b._", []),
        ("import a.b.*, c.Foo", [("Foo", "c", "Foo")]),
        ("import a.{Foo => _, given Show, *}", []),
        ("import a.b.{given Show}", []),
        ("import a.b.given Show", []),
        ("import Shape.parse", []),
    ],
)
def test_scala_imports(
    parser: TreeSitterParser, line: str, expected: list[tuple[str, str, str]]
) -> None:
    parsed = parser.parse_file("a.scala", f"{line}\n", "scala")
    assert [(i.name, i.module, i.original) for i in parsed.imports] == expected


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("import com.acme.util.Helper", [("Helper", "com.acme.util", "Helper")]),
        ("import com.acme.util.Helper as Tool", [("Tool", "com.acme.util", "Helper")]),
        ("import com.acme.util.helper", [("helper", "com.acme.util", "helper")]),
        ("import com.acme.util.*", []),
    ],
)
def test_kotlin_imports(
    parser: TreeSitterParser, line: str, expected: list[tuple[str, str, str]]
) -> None:
    parsed = parser.parse_file("a.kt", f"package app\n\n{line}\n", "kotlin")
    assert [(i.name, i.module, i.original) for i in parsed.imports] == expected


def test_kotlin_package_and_extension_signature(parser: TreeSitterParser) -> None:
    source = (
        "package com.acme.util\n\n"
        "object Helper {\n"
        "    @JvmStatic\n"
        "    fun File.asBody(type: String? = null): Body {\n"
        "        return make()\n"
        "    }\n"
        "}\n"
    )
    parsed = parser.parse_file("src/Helper.kt", source, "kotlin")
    assert parsed.packages == ["com.acme.util"]
    # The annotation isn't the signature: the `fun` line is.
    assert _defs(parsed)["Helper.asBody"].signature == (  # type: ignore[attr-defined]
        "fun File.asBody(type: String? = null): Body"
    )
    assert parser.parse_file("a.kt", "class X\n", "kotlin").packages == []


@pytest.mark.parametrize(
    ("declaration", "expected"),
    [
        ("@JvmStatic\n    private suspend fun a() {}", "private suspend fun a()"),
        ('@Deprecated("x") override fun b(): Int {', "override fun b(): Int"),
        ("internal inline fun <T> c() {}", "internal inline fun <T> c()"),
        ('@Suppress("u")\n    @JvmName("d")\n    fun d() {}', "fun d()"),
    ],
)
def test_kotlin_signatures_skip_annotations_but_keep_modifiers(
    parser: TreeSitterParser, declaration: str, expected: str
) -> None:
    closing = "\n        return 1\n    }" if declaration.endswith("{") else ""
    source = f"class R {{\n    {declaration}{closing}\n}}\n"
    (method,) = parser.parse_file("R.kt", source, "kotlin").definitions[0].children
    assert method.signature == expected


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("package a.b\nclass X\n", ["a.b"]),
        ("package a.b\npackage c\nclass X\n", ["a.b", "a.b.c"]),
        ("package a {\n  package b { class X }\n}\npackage c { class Y }\n", ["a", "a.b", "c"]),
        ("package a:\n  class X\n", ["a"]),
        ("package a\npackage object b { def f() = 1 }\n", ["a", "a.b"]),
        ("class X\n", []),
    ],
)
def test_scala_packages(parser: TreeSitterParser, source: str, expected: list[str]) -> None:
    assert parser.parse_file("a.scala", source, "scala").packages == expected


def test_zig_definitions_and_calls(parser: TreeSitterParser) -> None:
    source = """\
const Point = struct {
    x: i32,

    /// Twice x.
    pub fn double(self: Point) i32 {
        return add(self.x, self.x);
    }
};

const Color = enum { red, green };

fn add(a: i32, b: i32) i32 {
    return a + b;
}
"""
    parsed = parser.parse_file("a.zig", source, "zig")
    found = {d.qualified_name: d.kind for d in parsed.walk()}
    assert found == {
        "Point": "struct",
        "Point.double": "method",
        "Color": "enum",
        "add": "function",
    }
    assert "add" in {r.name for r in parsed.references}


def test_zig_methods_in_enums_and_generic_types(parser: TreeSitterParser) -> None:
    source = """\
const Color = enum {
    red,
    fn next(self: Color) Color {
        return self;
    }
};

fn List(comptime T: type) type {
    return struct {
        item: T,
        fn get(self: @This()) T {
            return self.item;
        }
    };
}
"""
    parsed = parser.parse_file("a.zig", source, "zig")
    assert {d.qualified_name: d.kind for d in parsed.walk()} == {
        "Color": "enum",
        "Color.next": "method",
        "List": "function",
        "List.get": "method",
    }


def test_zig_variable_of_an_anonymous_type_is_not_a_type(parser: TreeSitterParser) -> None:
    source = """\
const std = @import("std");
var state: struct { n: u32 } = .{ .n = 0 };
const max: usize = 10;
"""
    parsed = parser.parse_file("a.zig", source, "zig")
    assert parsed.definitions == []
    assert parsed.module_names == [(1, "std"), (2, "state"), (3, "max")]


def test_zig_file_doc_comment_stays_with_the_file(parser: TreeSitterParser) -> None:
    source = "//! About this file.\n/// Runs.\npub fn run() void {}\n"
    (run,) = parser.parse_file("a.zig", source, "zig").definitions
    assert (run.start_line, run.docstring) == (2, "/// Runs.")


def test_a_long_zig_block_is_parsed_quickly(parser: TreeSitterParser) -> None:
    lines = "".join(f"    const v{i} = make();\n    v{i}.run();\n" for i in range(1_000))
    source = f'const std = @import("std");\nfn f() void {{\n{lines}}}\n'

    started = time.perf_counter()
    parsed = parser.parse_file("a.zig", source, "zig")

    assert time.perf_counter() - started < 2
    assert len(parsed.references) == 2_000


def test_zig_deeply_nested_files_are_parsed_in_full(parser: TreeSitterParser) -> None:
    parts = " +\n".join(["first()", *['"a"'] * 1_500, "last()"])
    source = f'const std = @import("std");\nfn f() void {{\n    const s: T = {parts};\n}}\n'

    parsed = parser.parse_file("a.zig", source, "zig")

    assert [r.name for r in parsed.references] == ["first", "last"]


def test_python_form_feed_does_not_shift_line_numbers(parser: TreeSitterParser) -> None:
    source = "before = 1\n# comment\x0cstill line two\ndef after():\n    return 2\n"
    parsed = parser.parse_file("feed.py", source, "python")
    after = _defs(parsed)["after"]
    assert after.code_line == 3  # type: ignore[attr-defined]
    assert parsed.lines[after.code_line - 1] == "def after():"  # type: ignore[attr-defined]
