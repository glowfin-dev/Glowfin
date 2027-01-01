"""Tree-sitter source parser.

:class:`TreeSitterParser` parses a source file once and returns a :class:`ParsedFile`:

* the **definitions** (functions, methods, classes, structs, interfaces, …) as a tree, each with
  its name, kind, 1-based line span, signature and doc comment. A definition's span includes its
  decorators and the doc comment directly above it, so a chunk carries both;
* the **references**: every call site, with the called name and what it was called on
  (``self.store.get`` → name ``get``, qualifier ``self.store``);
* the **imports**: which local names a file binds to which modules.

The chunker turns definitions into index chunks; references and imports feed the symbol table
(:mod:`glowfin.storage.symbols`), which links callers to callees and ranks files for the repo map.

Grammars are loaded lazily and cached. A file whose language has no grammar comes back with no
definitions, and the chunker then splits it as plain text, so nothing is dropped from the index.
"""

from __future__ import annotations

import re
import textwrap
from dataclasses import dataclass, field
from functools import cache
from typing import TYPE_CHECKING

from tree_sitter import Language, Node, Parser

from glowfin.utils.lines import split_lines
from glowfin.utils.logger import get_logger

if TYPE_CHECKING:
    from collections.abc import Iterator

logger = get_logger("ingestion.parser")

# Grammar name -> (importable module, attribute returning the grammar pointer).
_GRAMMAR_MODULES: dict[str, tuple[str, str]] = {
    "python": ("tree_sitter_python", "language"),
    "go": ("tree_sitter_go", "language"),
    "javascript": ("tree_sitter_javascript", "language"),
    "typescript": ("tree_sitter_typescript", "language_typescript"),
    "tsx": ("tree_sitter_typescript", "language_tsx"),
    "rust": ("tree_sitter_rust", "language"),
    "c": ("tree_sitter_c", "language"),
    "cpp": ("tree_sitter_cpp", "language"),
    "java": ("tree_sitter_java", "language"),
    "ruby": ("tree_sitter_ruby", "language"),
    "php": ("tree_sitter_php", "language_php"),
    "csharp": ("tree_sitter_c_sharp", "language"),
    "kotlin": ("tree_sitter_kotlin", "language"),
    "swift": ("tree_sitter_swift", "language"),
    "objc": ("tree_sitter_objc", "language"),
    "bash": ("tree_sitter_bash", "language"),
    "ocaml": ("tree_sitter_ocaml", "language_ocaml"),
    "ocaml_interface": ("tree_sitter_ocaml", "language_ocaml_interface"),
    "dart": ("tree_sitter_dart", "language"),
    "perl": ("tree_sitter_perl", "language"),
    "julia": ("tree_sitter_julia", "language"),
    "lua": ("tree_sitter_lua", "language"),
    "solidity": ("tree_sitter_solidity", "language"),
    "elixir": ("tree_sitter_elixir", "language"),
    "scala": ("tree_sitter_scala", "language"),
    "zig": ("tree_sitter_zig", "language"),
}

_JS_DEFINITIONS = {
    "function_declaration": "function",
    "generator_function_declaration": "function",
    "class_declaration": "class",
    "abstract_class_declaration": "class",
    "method_definition": "method",
    "abstract_method_signature": "method",
    "interface_declaration": "interface",
    "type_alias_declaration": "type",
    "enum_declaration": "enum",
    "internal_module": "namespace",
}

# What makes an OCaml `let` a function rather than a value.
_OCAML_FUNCTION_PARTS = {"parameter", "fun_expression", "function_expression", "function_type"}

# What names a Lua function: `f`, `M.f` or `M:m` (not `t[k]`).
_LUA_TARGETS = frozenset({"identifier", "dot_index_expression", "method_index_expression"})

# Zig types have no name of their own: `const Point = struct {...};` names them.
_ZIG_TYPES = {
    "struct_declaration": "struct",
    "union_declaration": "struct",
    "opaque_declaration": "struct",
    "enum_declaration": "enum",
    "error_set_declaration": "enum",
}
# The nodes that declare names a call inside them can use.
_ZIG_SCOPES = {"source_file", "block", "function_declaration", *_ZIG_TYPES}

# Per grammar: definition node type -> symbol kind. Other nodes are traversed to reach nested
# definitions.
_DEFINITION_TYPES: dict[str, dict[str, str]] = {
    "python": {"function_definition": "function", "class_definition": "class"},
    "go": {
        "function_declaration": "function",
        "method_declaration": "method",
        "type_spec": "type",
        "type_alias": "type",
    },
    "javascript": _JS_DEFINITIONS,
    "typescript": _JS_DEFINITIONS,
    "tsx": _JS_DEFINITIONS,
    "rust": {
        "function_item": "function",
        "function_signature_item": "function",
        "struct_item": "struct",
        "union_item": "struct",
        "enum_item": "enum",
        "trait_item": "trait",
        "impl_item": "impl",
        "mod_item": "module",
        "macro_definition": "macro",
    },
    "c": {
        "function_definition": "function",
        "struct_specifier": "struct",
        "union_specifier": "struct",
        "enum_specifier": "enum",
    },
    "cpp": {
        "function_definition": "function",
        "class_specifier": "class",
        "struct_specifier": "struct",
        "union_specifier": "struct",
        "enum_specifier": "enum",
        "namespace_definition": "namespace",
    },
    "java": {
        "class_declaration": "class",
        "interface_declaration": "interface",
        "enum_declaration": "enum",
        "record_declaration": "class",
        "annotation_type_declaration": "interface",
        "method_declaration": "method",
        "constructor_declaration": "constructor",
        # A constant with a body overrides methods: LONG_OR_DOUBLE.readNumber, not readNumber
        # four times over. Plain constants aren't definitions (see _definition).
        "enum_constant": "constant",
    },
    "ruby": {
        "method": "function",
        "singleton_method": "method",
        "class": "class",
        "module": "module",
    },
    "php": {
        "function_definition": "function",
        "class_declaration": "class",
        "interface_declaration": "interface",
        "trait_declaration": "trait",
        "enum_declaration": "enum",
        "method_declaration": "method",
    },
    "csharp": {
        "class_declaration": "class",
        "interface_declaration": "interface",
        "struct_declaration": "struct",
        "record_declaration": "class",
        "enum_declaration": "enum",
        "method_declaration": "method",
        "constructor_declaration": "constructor",
        "namespace_declaration": "namespace",
    },
    "kotlin": {
        "class_declaration": "class",
        "object_declaration": "class",
        "function_declaration": "function",
    },
    "swift": {
        "class_declaration": "class",
        "protocol_declaration": "interface",
        "function_declaration": "function",
        "protocol_function_declaration": "method",
        "init_declaration": "constructor",
    },
    "objc": {
        "function_definition": "function",
        "struct_specifier": "struct",
        "union_specifier": "struct",
        "enum_specifier": "enum",
        "class_interface": "class",
        "class_implementation": "class",
        "protocol_declaration": "interface",
        "method_declaration": "method",
        "method_definition": "method",
    },
    "bash": {"function_definition": "function"},
    "ocaml": {
        "let_binding": "function",
        "external": "function",
        "type_binding": "type",
        "module_binding": "module",
        "module_type_definition": "interface",
        "class_binding": "class",
        "method_definition": "method",
    },
    "ocaml_interface": {"type_binding": "type", "module_binding": "module"},
    "dart": {
        "class_definition": "class",
        "mixin_declaration": "class",
        "enum_declaration": "enum",
        "extension_declaration": "class",
        "extension_type_declaration": "class",
        "method_signature": "method",
        "function_signature": "function",
        "constructor_signature": "constructor",
        "constant_constructor_signature": "constructor",
        "redirecting_factory_constructor_signature": "constructor",
    },
    "perl": {
        "package_statement": "module",
        "class_statement": "class",
        "subroutine_declaration_statement": "function",
        "method_declaration_statement": "function",
    },
    "julia": {
        "function_definition": "function",
        "macro_definition": "macro",
        "struct_definition": "struct",
        "abstract_definition": "interface",
        "primitive_definition": "type",
        "module_definition": "module",
    },
    "lua": {"function_declaration": "function"},
    "solidity": {
        "contract_declaration": "class",
        "library_declaration": "class",
        "interface_declaration": "interface",
        "struct_declaration": "struct",
        "enum_declaration": "enum",
        "event_definition": "type",
        "error_declaration": "type",
        "user_defined_type_definition": "type",
        "function_definition": "function",
        "modifier_definition": "function",
        "constructor_definition": "constructor",
        "fallback_receive_definition": "function",
    },
    "scala": {
        "class_definition": "class",
        "object_definition": "class",
        "given_definition": "class",
        "trait_definition": "trait",
        "enum_definition": "enum",
        "type_definition": "type",
        "package_object": "module",
        "function_definition": "function",
        "function_declaration": "function",
    },
    "zig": {"function_declaration": "function"},
}

# Call-site node types per grammar.
_CALL_TYPES: dict[str, set[str]] = {
    "python": {"call"},
    "go": {"call_expression"},
    "javascript": {"call_expression", "new_expression"},
    "typescript": {"call_expression", "new_expression"},
    "tsx": {"call_expression", "new_expression"},
    "rust": {"call_expression", "macro_invocation"},
    "c": {"call_expression"},
    "cpp": {"call_expression"},
    "java": {"method_invocation", "object_creation_expression"},
    "ruby": {"call"},
    "php": {
        "function_call_expression",
        "member_call_expression",
        "scoped_call_expression",
        "object_creation_expression",
    },
    "csharp": {"invocation_expression", "object_creation_expression"},
    "kotlin": {"call_expression"},
    "swift": {"call_expression"},
    "objc": {"call_expression", "message_expression"},
    "bash": {"command"},
    "ocaml": {"application_expression", "infix_expression"},
    "dart": {
        "selector",
        "const_object_expression",
        "new_expression",
        "cascade_section",
        "initializer_list_entry",
        "redirection",
    },
    "perl": {
        "function_call_expression",
        "method_call_expression",
        "func1op_call_expression",
        "ambiguous_function_call_expression",  # `helper $x;` — a call without parentheses
    },
    "julia": {"call_expression"},
    "lua": {"function_call"},
    "solidity": {"call_expression", "emit_statement", "revert_statement", "modifier_invocation"},
    "elixir": {"call"},
    "scala": {"call_expression", "instance_expression", "infix_expression"},
    "zig": {"call_expression"},
}

# Elixir definitions are `call` nodes distinguished by the name they call: `defmodule`, `def`,
# `defp`, and their relatives.
_ELIXIR_DEFINITIONS: dict[str, str] = {
    "defmodule": "module",
    "defprotocol": "interface",
    "defimpl": "impl",
    "def": "function",
    "defp": "function",
    "defmacro": "macro",
    "defmacrop": "macro",
    "defguard": "function",
    "defguardp": "function",
    "defdelegate": "function",
}
# Elixir macros and directives the grammar parses as calls but that are not calls to link.
_ELIXIR_NOT_CALLS = frozenset(
    {
        "alias",
        "import",
        "require",
        "use",
        "defstruct",
        "defexception",
        "quote",
        "unquote",
        "unquote_splicing",
        "if",
        "unless",
        "case",
        "cond",
        "with",
        "for",
        "try",
        "receive",
        "raise",
        "reraise",
        "throw",
        "exit",
        "send",
    }
)

# Kinds that hold other definitions; a function directly inside a class-like one is a method.
CONTAINER_KINDS = frozenset(
    {"class", "struct", "interface", "impl", "trait", "type", "enum", "module", "namespace"}
)
_CLASS_LIKE_KINDS = {"class", "struct", "interface", "impl", "trait", "enum"}
# Siblings directly above a definition that belong to it (doc comments, attributes).
_ATTACHED_TYPES = {"comment", "line_comment", "block_comment", "attribute_item", "decorator"}

_WS_RE = re.compile(r"\s+")
_CSHARP_IF_RE = re.compile(rb"(?m)^[ \t]*#[ \t]*(if|elif|else|endif)\b[^\r\n]*")
# Comments, strings and characters, which may hold brackets of their own.
_CSHARP_TEXT_RE = re.compile(
    rb"//[^\n]*|/\*.*?\*/|\"\"\".*?\"\"\"|(?:@\$?|\$@)\"(?:[^\"]|\"\")*\""
    rb"|\"(?:\\.|[^\"\\\n])*\"|'(?:\\.|[^'\\\n])+'",
    re.DOTALL,
)
_CSHARP_CHAIN_TYPES = {
    "conditional_access_expression",
    "member_access_expression",
    "invocation_expression",
    "element_access_expression",
    "postfix_unary_expression",  # `a?.b()!.c()`
}
_IDENT_RE = re.compile(r"[A-Za-z_$][\w$]*")
_ELIXIR_IDENT_RE = re.compile(r"[A-Za-z_][\w]*[?!]?")
# Julia identifiers may end in `!` (`reset!(x)` bang-free mutation is the convention).
_JULIA_IDENT_RE = re.compile(r"[A-Za-z_$][\w$]*!?")
_SIGNATURE_CHARS = 240
_DOC_CHARS = 600
# Every definition holds the names of all those around it, so memory grows with the square of the
# nesting. A file nested deeper than this, which only generated code is, is read as plain text.
MAX_DEFINITION_DEPTH = 2_000


@dataclass
class Definition:
    """A named definition in a source file (or a section of a document)."""

    name: str
    kind: str
    start_line: int  # 1-based, inclusive; includes decorators and the doc comment above
    end_line: int  # 1-based, inclusive
    signature: str = ""
    docstring: str = ""
    parent: str = ""  # qualified name of the enclosing definition, "" at the top level
    children: list[Definition] = field(default_factory=list)
    code_line: int = 0  # where the definition itself starts, below its doc comment; 0: not set
    depth: int = 0  # how many definitions of the source file are around it

    @property
    def qualified_name(self) -> str:
        return f"{self.parent}.{self.name}" if self.parent else self.name


@dataclass(frozen=True)
class Reference:
    """A call site: ``qualifier.name(...)`` on ``line``."""

    name: str
    qualifier: str
    line: int


@dataclass(frozen=True)
class Import:
    """A name bound by an import: ``from module import original as name``."""

    name: str
    module: str
    original: str = ""
    # The lines an OCaml `open` is in effect on.
    start: int = 0
    end: int = 0


@dataclass
class ParsedFile:
    """Everything the indexer needs from one file."""

    path: str
    language: str
    lines: list[str]
    definitions: list[Definition] = field(default_factory=list)
    references: list[Reference] = field(default_factory=list)
    imports: list[Import] = field(default_factory=list)
    # Names declared at the top level outside any definition (constants, variables, macros), as
    # (line, name): they name the module code that holds them.
    module_names: list[tuple[int, str]] = field(default_factory=list)
    # The packages the file declares (Scala, whose folders needn't match them).
    packages: list[str] = field(default_factory=list)
    # Index the lines between definitions too (module code, text before the first heading).
    # Off for notebooks, where those lines are cell outputs and JSON metadata.
    index_gaps: bool = True

    def walk(self) -> Iterator[Definition]:
        """Every definition, depth first, in source order."""
        stack = list(reversed(self.definitions))
        while stack:
            definition = stack.pop()
            yield definition
            stack.extend(reversed(definition.children))


def grammar_for(language: str, path: str = "") -> str:
    """The grammar to parse ``path`` with: TSX files need the TSX flavour of TypeScript."""
    if language == "typescript" and path.endswith(".tsx"):
        return "tsx"
    if language == "ocaml" and path.endswith(".mli"):
        return "ocaml_interface"
    return language


@cache
def load_language(grammar: str) -> Language | None:
    """Import and cache the tree-sitter grammar ``grammar`` (``None`` if unavailable)."""
    spec = _GRAMMAR_MODULES.get(grammar)
    if spec is None:
        return None
    module_name, attr = spec
    try:
        module = __import__(module_name)
        return Language(getattr(module, attr)())
    except Exception as exc:  # pragma: no cover - missing optional grammar
        logger.warning("Could not load grammar for %s: %s", grammar, exc)
        return None


class _NestedTooDeeplyError(Exception):
    """Definitions are nested deeper than ``MAX_DEFINITION_DEPTH``."""


class TreeSitterParser:
    """Parses source files into :class:`ParsedFile` objects."""

    def parse_file(self, path: str, content: str, language: str) -> ParsedFile:
        lines = split_lines(content)
        grammar = grammar_for(language, path)
        ts_language = load_language(grammar)
        if ts_language is None:
            return ParsedFile(path, language, lines)
        source = content.encode("utf-8")
        parser = Parser(ts_language)
        root = (
            _csharp_root(parser, source) if grammar == "csharp" else parser.parse(source).root_node
        )
        try:
            return _Extractor(path, language, grammar, source, lines).run(root)
        except _NestedTooDeeplyError:
            logger.warning(
                "%s has definitions nested more than %d deep, so it is read as plain text",
                path,
                MAX_DEFINITION_DEPTH,
            )
            return ParsedFile(path, language, lines)


class _Extractor:
    def __init__(
        self, path: str, language: str, grammar: str, source: bytes, lines: list[str]
    ) -> None:
        self.path = path
        self.language = language
        self.grammar = grammar
        self.source = source
        self.lines = lines
        self.definition_types = _DEFINITION_TYPES.get(grammar, {})
        self.call_types = _CALL_TYPES.get(grammar, set())
        self.references: list[Reference] = []
        self.imports: list[Import] = []
        self._current_package = ""  # Perl: the last `package Name;` statement seen
        # Zig: the names standing for the standard library, and each scope's declarations.
        self._zig_std: set[str] = set()
        self._zig_scopes: dict[int, dict[str, bool | None]] = {}
        self._csharp_starts: dict[int, int | None] = {}  # see `_csharp_object_start`

    def run(self, root: Node) -> ParsedFile:
        self.root = root
        if self.grammar == "zig":
            self._zig_imports(root)  # first: a call checks whether its name is from `std`
            self._zig_std = {i.name for i in self.imports if i.module == "std"}
        definitions = self._collect(root)
        return ParsedFile(
            self.path,
            self.language,
            self.lines,
            definitions,
            self.references,
            self.imports,
            module_names=self._module_names(root),
            packages=self._scala_packages(root) if self.grammar == "scala" else [],
        )

    def _module_names(self, root: Node) -> list[tuple[int, str]]:
        """Constants, variables and macros declared at the top level, with their lines."""
        names: list[tuple[int, str]] = []
        for node in root.named_children:
            if node.type == "export_statement":  # JS/TS: export const X = ...
                node = node.child_by_field_name("declaration") or node
            for name_node in self._declared(node):
                names.append((name_node.start_point[0] + 1, self._text(name_node)))
        return names

    def _declared(self, node: Node) -> list[Node]:
        """The identifier nodes a top-level declaration ``node`` binds (none for other nodes)."""
        grammar, kind = self.grammar, node.type
        if grammar == "go" and kind in {"var_declaration", "const_declaration"}:
            specs = [
                spec
                for child in node.named_children
                for spec in ([child] if child.type.endswith("_spec") else child.named_children)
                if spec.type.endswith("_spec")
            ]
            return [n for spec in specs for n in spec.children_by_field_name("name")]
        if grammar == "python" and kind == "expression_statement" and node.named_children:
            assignment = node.named_children[0]
            if assignment.type != "assignment":
                return []
            left = assignment.child_by_field_name("left")
            if left is None:
                return []
            if left.type == "identifier":
                return [left]
            return [n for n in left.named_children if n.type == "identifier"]
        if grammar in {"javascript", "typescript", "tsx"} and kind in {
            "lexical_declaration",
            "variable_declaration",
        }:
            declared = []
            for declarator in node.named_children:
                if declarator.type != "variable_declarator":
                    continue
                name = declarator.child_by_field_name("name")
                if name is not None and name.type == "identifier":
                    declared.append(name)
            return declared
        if grammar == "rust" and kind in {"const_item", "static_item"}:
            name = node.child_by_field_name("name")
            return [name] if name is not None else []
        if grammar in {"c", "cpp", "objc"} and kind in {"preproc_def", "preproc_function_def"}:
            name = node.child_by_field_name("name")
            return [name] if name is not None else []
        if grammar == "zig" and kind == "variable_declaration":
            # The first identifier is the name; later ones are its type or value.
            return [n for n in node.named_children if n.type == "identifier"][:1]
        if grammar == "ocaml_interface" and kind in {"value_specification", "external"}:
            return [n for n in node.named_children if n.type == "value_name"]
        return []

    # --- traversal ------------------------------------------------------------------------
    def _collect(self, root: Node) -> list[Definition]:
        """The definitions under ``root``, recording references and imports on the way.

        Depth first and in source order, with a stack of its own: a string built from a thousand
        ``+`` parts nests a thousand nodes deep, more than Python lets a function call itself.
        """
        top: list[Definition] = []
        # Per node being walked: its named children, the next one to visit, the definition around
        # them, and the list that takes the definitions found there.
        # In Perl, restore the package active on entry when leaving each block.
        stack: list[tuple[Node, list[Node], int, Definition | None, list[Definition], str]] = [
            (root, root.named_children, 0, None, top, self._current_package)
        ]
        while stack:
            node, children, i, parent, found, package = stack.pop()
            if i == len(children):
                self._current_package = package
                continue
            child = children[i]
            after = i + 1
            match = self._definition(child, parent)
            if match is None:
                if self._lua_require(child):
                    # `local util = require("app.util")` binds an import, not a call to chase.
                    stack.append((node, children, after, parent, found, package))
                    continue
                if self._skip_subtree(child):
                    stack.append((node, children, after, parent, found, package))
                    continue
                if self.grammar == "elixir" and child.type == "unary_operator":
                    self._elixir_capture_reference(child)
                if self._is_import(child):
                    self._import(child)
                elif child.type in self.call_types:
                    self._reference(child)
                stack.append((node, children, after, parent, found, package))
                stack.append((child, child.named_children, 0, parent, found, self._current_package))
                continue
            definition, body = match
            definition.depth = parent.depth + 1 if parent else 0
            if definition.depth == MAX_DEFINITION_DEPTH:
                raise _NestedTooDeeplyError
            found.append(definition)
            inside = [] if body is None else [(body, definition.children)]
            if self.grammar == "dart":
                # Bodyless constructors have their metadata outside the declaration.
                outside = node.type == "declaration" and definition.kind == "constructor"
                self._dart_metadata(node if outside else child, definition)
                if (
                    child.type in {"function_signature", "method_signature"}
                    and after < len(children)
                    and children[after].type == "function_body"
                ):
                    # A constructor with a body keeps its initializers inside the signature: their
                    # calls count, but definitions in them are dropped.
                    inside = [(p, []) for p in child.named_children if p.type == "initializers"]
                    inside.append((children[after], definition.children))
                    definition.end_line = children[after].end_point[0] + 1
                    after += 1
            stack.append((node, children, after, parent, found, package))
            for part, into in reversed(inside):  # the last one pushed is walked first
                stack.append(
                    (part, part.named_children, 0, definition, into, self._current_package)
                )
        return top

    def _skip_subtree(self, node: Node) -> bool:
        """Elixir module attributes (`@doc`, `@spec`, ...) are declarations, not calls."""
        return (
            self.grammar == "elixir"
            and node.type == "unary_operator"
            and self._text(node).startswith("@")
        )

    def _dart_metadata(self, node: Node, definition: Definition) -> None:
        """Take the doc comments and annotations above ``node`` into ``definition``."""
        sibling = node.prev_named_sibling
        doc_lines: list[str] = []
        while sibling is not None:
            if sibling.type == "comment" and self._text(sibling).startswith("//"):
                sibling = sibling.prev_named_sibling
                continue
            if sibling.type not in {"documentation_comment", "annotation"}:
                break
            if sibling.type == "documentation_comment":
                doc_lines.append(self._text(sibling).lstrip("/").strip())
            definition.start_line = min(definition.start_line, sibling.start_point[0] + 1)
            sibling = sibling.prev_named_sibling
        if doc_lines:
            definition.docstring = " ".join(reversed(doc_lines))[:_DOC_CHARS]

    def _definition(
        self, node: Node, parent: Definition | None
    ) -> tuple[Definition, Node | None] | None:
        """The definition ``node`` starts, with the node holding its nested code."""
        if self.grammar == "elixir" and node.type == "call":
            return self._elixir_definition(node, parent)
        kind = self.definition_types.get(node.type)
        if kind is None:
            if self.grammar == "julia" and node.type == "assignment":
                return self._julia_short_form(node, parent)
            return self._function_variable(node, parent)
        if self.language == "ocaml":
            return self._ocaml_definition(node, kind, parent)
        if self.grammar == "lua":
            return self._lua_function(node, parent)
        if self.grammar == "objc" and node.type == "function_definition":
            body = node.child_by_field_name("body")
            header = (
                self._text(node)
                if body is None
                else self.source[node.start_byte : body.start_byte].decode(
                    "utf-8", errors="replace"
                )
            )
            stripped = header.lstrip()
            if (
                "(" not in header
                or ":" in header
                or re.match(r"(?:else\s+)?(?:if|for|while|switch)\s*\(", stripped)
            ):
                return None  # A control-flow fragment recovered as a C function.
        if node.type in {"struct_specifier", "union_specifier", "enum_specifier", "enum_constant"}:
            if node.child_by_field_name("body") is None:
                return None  # a use of the type (struct foo x;), or a plain enum constant
        name = self._name(node)
        if (
            kind == "function"
            and parent is not None
            and parent.kind in _CLASS_LIKE_KINDS
            and self.grammar != "elixir"
        ):
            kind = "method"
        if node.type == "method" and parent is None:
            kind = "function"  # a Ruby method outside any class
        if self.grammar == "dart" and node.type == "method_signature":
            if any(
                c.type in {"constructor_signature", "factory_constructor_signature"}
                for c in node.named_children
            ):
                kind = "constructor"
        if self.grammar == "scala":
            if name is None:
                return None  # `given Ordering[Foo] with ...`: only its methods have names
            if name == "this":
                kind = "constructor"  # `def this(...)`
        if (
            self.grammar == "zig"
            and parent is not None
            and node.parent is not None
            and node.parent.type in _ZIG_TYPES
        ):
            kind = "method"  # also in an enum, or in the type a generic function returns
        definition_node = node
        if (
            self.grammar == "go"
            and node.type in {"type_spec", "type_alias"}
            and node.parent is not None
            and node.parent.type == "type_declaration"
        ):
            type_specs = [
                child
                for child in node.parent.named_children
                if child.type in {"type_spec", "type_alias"}
            ]

            if len(type_specs) == 1:
                definition_node = node.parent
        definition = self._make(
            definition_node,
            node,
            name or "<anonymous>",
            kind,
            parent,
        )
        if self.grammar == "scala":
            # Code laid out by indentation ends where the next code starts, blank lines and the
            # comments above that code included.
            end = node.end_byte
            leaf: Node | None = _last_leaf(node)
            while leaf is not None and _comment_outside(leaf, node):
                end = leaf.start_byte
                leaf = leaf.prev_sibling
            written = self.source[node.start_byte : end].rstrip()
            definition.end_line = node.start_point[0] + written.count(b"\n") + 1
        if node.type == "method_declaration" and self.grammar == "go":
            definition.parent = self._go_receiver(node)  # `func (c *Command) Run()`: Command.Run
        if self.grammar == "perl" and node.type in {"package_statement", "class_statement"}:
            # One separator everywhere: `Zoo::Dog` here, `Zoo.Dog` in a call qualifier.
            # Stored as name `Dog` in parent `Zoo`, so `Zoo::Dog` is searchable.
            full = definition.name.replace("::", ".")
            if node.type == "package_statement" and not any(
                c.type == "block" for c in node.named_children
            ):
                # `package Foo;` applies to the subs that follow it in the file; the
                # block form (`package Foo { ... }`) holds its subs as children instead.
                self._current_package = full
            if "." in full:
                prefix, _, last = full.rpartition(".")
                definition.name = last
                definition.parent = f"{definition.parent}.{prefix}" if definition.parent else prefix
            else:
                definition.name = full
        elif self.grammar == "perl" and node.type in {
            "subroutine_declaration_statement",
            "method_declaration_statement",
        }:
            qualified = definition.name.split("::")
            if len(qualified) > 1:  # `sub Zoo::Dog::greet { ... }`
                definition.name = qualified[-1]
                owner = ".".join(qualified[:-1])
                definition.parent = f"{definition.parent}.{owner}" if definition.parent else owner
            elif parent is None and self._current_package:
                definition.parent = self._current_package  # a sub in the file's current package
        elif self.grammar == "julia" and node.type in {"function_definition", "macro_definition"}:
            signature = next((c for c in node.named_children if c.type == "signature"), None)
            call = (
                self._julia_call_of(signature.named_children[0])
                if signature is not None and signature.named_children
                else None
            )
            module = self._julia_module_of(call) if call is not None else ""
            if module:  # `function Base.length(...)`: only `Base.length(...)` calls reach it
                definition.parent = f"{definition.parent}.{module}" if definition.parent else module
        return definition, node

    def _elixir_definition(
        self, node: Node, parent: Definition | None
    ) -> tuple[Definition, Node | None] | None:
        """A `def`, `defp`, `defmodule` or related call; the grammar sees them all as calls."""
        target = node.child_by_field_name("target")
        if target is None or target.type != "identifier":
            return None
        keyword = self._text(target)
        kind = _ELIXIR_DEFINITIONS.get(keyword)
        if kind is None:
            return None
        arguments = next((c for c in node.named_children if c.type == "arguments"), None)
        if arguments is None:
            return None
        if keyword in {"defmodule", "defprotocol"}:
            name = self._elixir_module_name(arguments)
        elif keyword == "defimpl":
            name = self._elixir_impl_name(arguments)
        else:
            name = self._elixir_function_name(arguments)
        if not name:
            return None
        definition = self._make(node, node, name, kind, parent)
        if keyword in {"defmodule", "defprotocol", "defimpl"} and "." in definition.name:
            prefix, _, last = definition.name.rpartition(".")
            definition.name = last
            definition.parent = f"{definition.parent}.{prefix}" if definition.parent else prefix
        body = self._elixir_body(node, arguments)
        if keyword in {"defmodule", "defprotocol", "defimpl"} and body is not None:
            moduledoc = self._elixir_moduledoc(body)
            if moduledoc:
                definition.docstring = (
                    f"{definition.docstring}\n\n{moduledoc}" if definition.docstring else moduledoc
                )[:_DOC_CHARS]
        return definition, body

    def _elixir_attribute(self, node: Node) -> tuple[str, str] | None:
        if node.type != "unary_operator":
            return None
        operand = node.child_by_field_name("operand")
        if operand is None or operand.type != "call":
            return None
        target = operand.child_by_field_name("target")
        if target is None or target.type != "identifier":
            return None
        name = self._text(target)
        arguments = next((c for c in operand.named_children if c.type == "arguments"), None)
        if arguments is None or not arguments.named_children:
            return name, ""
        value = arguments.named_children[0]
        if value.type not in {"string", "sigil"}:
            return name, ""
        content = next((c for c in value.named_children if c.type == "quoted_content"), None)
        if content is None:
            return name, ""
        return name, textwrap.dedent(self._text(content)).strip()

    def _elixir_moduledoc(self, body: Node) -> str:
        for child in body.named_children:
            attribute = self._elixir_attribute(child)
            if attribute is not None and attribute[0] == "moduledoc" and attribute[1]:
                return attribute[1]
        return ""

    def _elixir_module_name(self, arguments: Node) -> str | None:
        first = arguments.named_children[0] if arguments.named_children else None
        if first is not None and first.type == "alias":
            return self._text(first)
        return None

    def _elixir_impl_name(self, arguments: Node) -> str | None:
        """`defimpl Size, for: User` is the module `Size.User`; without `for:` it is `Size`."""
        parts = arguments.named_children
        protocol = self._text(parts[0]) if parts and parts[0].type == "alias" else ""
        if not protocol:
            return None
        for child in parts:
            if child.type != "keywords":
                continue
            for pair in child.named_children:
                if pair.type != "pair":
                    continue
                key = next((c for c in pair.named_children if c.type == "keyword"), None)
                if key is None or self._text(key).strip() != "for:":
                    continue
                value = next((c for c in pair.named_children if c != key), None)
                if value is not None and value.type == "list":
                    value = value.named_children[0] if value.named_children else None
                if value is not None and value.type == "alias":
                    return f"{protocol}.{self._text(value)}"
        return protocol

    def _elixir_function_name(self, arguments: Node) -> str | None:
        first = arguments.named_children[0] if arguments.named_children else None
        if first is not None and first.type == "binary_operator":
            operator = first.child_by_field_name("operator")
            if operator is None or self._text(operator) != "when":
                return None  # an operator definition or a pattern match, not a named head
            first = first.child_by_field_name("left")
        if first is None:
            return None
        if first.type == "identifier":
            return self._text(first)
        if first.type != "call":
            return None
        target = first.child_by_field_name("target")
        if target is not None and target.type == "identifier":
            return self._text(target)
        return None

    def _elixir_body(self, node: Node, arguments: Node) -> Node | None:
        for child in node.named_children:
            if child.type == "do_block":
                return child
        for keywords in arguments.named_children:
            if keywords.type != "keywords":
                continue
            for pair in keywords.named_children:
                if pair.type != "pair":
                    continue
                key = next((c for c in pair.named_children if c.type == "keyword"), None)
                if key is not None and self._text(key).strip() == "do:":
                    return pair
        return None

    def _elixir_import(self, node: Node) -> None:
        target = node.child_by_field_name("target")
        if target is None or target.type != "identifier":
            return
        keyword = self._text(target)
        arguments = next((c for c in node.named_children if c.type == "arguments"), None)
        if arguments is None:
            return
        parts = arguments.named_children
        first = next((c for c in parts if c.type not in {"keywords", "comment"}), None)
        if first is None:
            return
        if keyword == "alias":
            alias = ""
            for child in parts:
                if child.type != "keywords":
                    continue
                for pair in child.named_children:
                    if pair.type != "pair":
                        continue
                    key = next((c for c in pair.named_children if c.type == "keyword"), None)
                    value = next((c for c in pair.named_children if c != key), None)
                    if key is not None and self._text(key).strip() == "as:" and value is not None:
                        alias = self._text(value)
            for module, default_name in self._elixir_alias_targets(first):
                self.imports.append(Import(alias or default_name, module))
            return
        module = self._text(first)
        if not module:
            return
        only = self._elixir_only_names(parts)
        if only:
            self.imports.extend(Import(name, module, name) for name in only)
        else:
            self.imports.append(Import(module, module, "*"))

    def _elixir_alias_targets(self, node: Node) -> list[tuple[str, str]]:
        if node.type == "alias":
            module = self._text(node)
            return [(module, module.rsplit(".", 1)[-1])] if module else []
        if node.type == "dot":
            left = node.child_by_field_name("left")
            right = node.child_by_field_name("right")
            if left is not None and right is not None and right.type == "tuple":
                prefix = self._text(left)
                targets: list[tuple[str, str]] = []
                for child in right.named_children:
                    if child.type != "alias":
                        continue
                    suffix = self._text(child)
                    module = f"{prefix}.{suffix}" if suffix else prefix
                    targets.append((module, module.rsplit(".", 1)[-1]))
                return targets
        return []

    def _elixir_only_names(self, parts: list[Node]) -> list[str]:
        for child in parts:
            if child.type != "keywords":
                continue
            for pair in child.named_children:
                if pair.type != "pair":
                    continue
                key = next((c for c in pair.named_children if c.type == "keyword"), None)
                if key is None or self._text(key).strip() != "only:":
                    continue
                value = next((c for c in pair.named_children if c != key), None)
                if value is None or value.type != "list":
                    return []
                names: list[str] = []
                for item in value.named_children:
                    pairs = item.named_children if item.type == "keywords" else [item]
                    for entry in pairs:
                        if entry.type != "pair":
                            continue
                        name = next((c for c in entry.named_children if c.type == "keyword"), None)
                        if name is not None:
                            names.append(self._text(name).strip().rstrip(":"))
                return names
        return []

    def _ocaml_definition(
        self, node: Node, kind: str, parent: Definition | None
    ) -> tuple[Definition, Node] | None:
        """A named OCaml binding, or ``None`` for a plain value or a local ``let ... in``."""
        parts = node.named_children
        name = next((c for c in parts if c.type.endswith(("_name", "type_constructor"))), None)
        holder = node.parent
        if name is None or holder is None:
            return None
        if node.type == "let_binding" and (
            (holder.parent is not None and holder.parent.type == "let_expression")
            or not any(c.type in _OCAML_FUNCTION_PARTS for c in parts)
        ):
            return None
        # `let f = ... and g = ...` is one node: the first binding takes `let` and its comment.
        first = node.type.endswith("_binding") and holder.named_children[0] == node
        definition = self._make(holder if first else node, node, self._text(name), kind, parent)
        definition.end_line = node.end_point[0] + 1
        return definition, node

    def _julia_short_form(
        self, node: Node, parent: Definition | None
    ) -> tuple[Definition, Node] | None:
        """``helper(name) = uppercase(name)``: an assignment whose left side is a call."""
        if not node.named_children:
            return None  # a plain assignment of a value, not a definition
        call = self._julia_call_of(node.named_children[0])
        if call is None:
            return None
        name = self._julia_callee_name(call)
        if not name:
            return None
        definition = self._make(node, node, name, "function", parent)
        module = self._julia_module_of(call)  # `Base.length(...) = ...` belongs to Base
        if module:
            definition.parent = f"{definition.parent}.{module}" if definition.parent else module
        return definition, node

    @staticmethod
    def _julia_call_of(node: Node) -> Node | None:
        """The call at the head of ``node``, unwrapping ``where`` clauses and ``::`` types."""
        while node.type in {"where_expression", "typed_expression"} and node.named_children:
            node = node.named_children[0]
        return node if node.type == "call_expression" else None

    def _julia_callee_name(self, call: Node) -> str:
        """The name a Julia call or signature call refers to: ``helper`` for
        ``helper(x)``, ``helper`` for ``Demo.helper(x)``, ``+`` for ``+(a, b)``."""
        if not call.named_children:
            return ""
        return self._julia_target_name(call.named_children[0])

    def _julia_target_name(self, callee: Node) -> str:
        """``Foo`` for ``Foo{T}(x)``, ``+`` for ``Base.:+(x)``, ``helper`` for ``Demo.helper(x)``."""
        if callee.type == "parametrized_type_expression" and callee.named_children:
            return self._julia_target_name(callee.named_children[0])
        if callee.type == "field_expression":
            parts = [self._julia_part_name(c) for c in callee.named_children]
            parts = [part for part in parts if part]
            return parts[-1] if parts else ""
        return self._julia_part_name(callee)

    def _julia_part_name(self, node: Node) -> str:
        if node.type == "quote_expression":  # `Base.:+`, `Base.:(==)`: look inside, too
            stack = list(node.named_children)
            while stack:
                child = stack.pop(0)
                if child.type == "operator":
                    return self._text(child)
                stack[0:0] = child.named_children
            return ""
        if node.type in {"identifier", "operator"}:
            return self._text(node)
        return ""

    def _julia_module_of(self, call: Node) -> str:
        """The module a definition is qualified by: ``Base`` for ``Base.length(x)``, else ````."""
        if not call.named_children:
            return ""
        callee = call.named_children[0]
        if callee.type != "field_expression":
            return ""
        parts = [self._julia_part_name(c) for c in callee.named_children]
        parts = [part for part in parts if part]
        return ".".join(parts[:-1])

    def _julia_signature_name(self, node: Node) -> str | None:
        """``f`` for ``f(x)::Int``, ``foo`` for a bodyless ``function foo end``."""
        signature = next((c for c in node.named_children if c.type == "signature"), None)
        if signature is None or not signature.named_children:
            return None
        head = signature.named_children[0]
        call = self._julia_call_of(head)
        if call is not None:
            return self._julia_callee_name(call) or None
        while head.type in {"where_expression", "typed_expression"} and head.named_children:
            head = head.named_children[0]
        return self._julia_part_name(head) or None

    @staticmethod
    def _first_identifier(node: Node) -> Node | None:
        """The first identifier in ``node``, reading depth-first."""
        for child in node.named_children:
            if child.type == "identifier":
                return child
            found = _Extractor._first_identifier(child)
            if found is not None:
                return found
        return None

    def _lua_function(
        self, node: Node, parent: Definition | None
    ) -> tuple[Definition, Node] | None:
        """``function M.f()`` is ``f`` in ``M``; with a ``:`` it is the method ``m`` of ``M.C``."""
        target = node.child_by_field_name("name")
        method = target is not None and target.type == "method_index_expression"
        return self._lua_named(node, node, target, "method" if method else "function", parent)

    def _lua_binding(self, node: Node) -> tuple[list[Node], list[Node]]:
        """The names and values of a Lua assignment: ``a, b = f, g`` gives two of each."""
        assignment: Node | None = node
        if node.type == "variable_declaration":  # `local a = ...`
            assignment = next(
                (c for c in node.named_children if c.type == "assignment_statement"), None
            )
        if assignment is None or assignment.type != "assignment_statement":
            return [], []
        targets = [
            name
            for child in assignment.named_children
            if child.type == "variable_list"
            for name in child.children_by_field_name("name")
        ]
        values = [
            value
            for child in assignment.named_children
            if child.type == "expression_list"
            for value in child.children_by_field_name("value")
        ]
        return targets, values

    def _lua_function_value(
        self, node: Node, parent: Definition | None
    ) -> tuple[Definition, Node] | None:
        """``M.setup = function() ... end``, also ``local f = function() ... end``: a function
        bound to one name. One of several (``a, b = f, g``) names nothing."""
        targets, values = self._lua_binding(node)
        if len(targets) != 1 or len(values) != 1 or values[0].type != "function_definition":
            return None
        return self._lua_named(node, values[0], targets[0], "function", parent)

    def _lua_require(self, node: Node) -> bool:
        """``local util = require("app.util")``: record ``util`` as imported from ``app.util``.

        One local name bound to one ``require`` of a plain string. ``a, b = require(...), ...``
        and ``require(name)`` name nothing the symbol table can place, so they stay ordinary
        calls, as does a ``require`` whose value is used through something else."""
        if self.grammar != "lua" or node.type != "variable_declaration":
            return False
        targets, values = self._lua_binding(node)
        if len(targets) != 1 or len(values) != 1 or targets[0].type != "identifier":
            return False
        call = values[0]
        name = call.child_by_field_name("name") if call.type == "function_call" else None
        arguments = call.child_by_field_name("arguments") if call.type == "function_call" else None
        if name is None or arguments is None or self._text(name) != "require":
            return False
        if len(arguments.named_children) != 1 or arguments.named_children[0].type != "string":
            return False
        string = arguments.named_children[0]
        module = self._text(string.child_by_field_name("content")) or self._text(string).strip(
            "\"'`"
        )
        # Some projects name the file by path: `require "spec/upgrade_helpers"`.
        module = module.removeprefix("./").replace("/", ".")
        if not module:
            return False
        self.imports.append(Import(self._text(targets[0]), module))
        return True

    def _lua_named(
        self,
        outer: Node,
        inner: Node,
        target: Node | None,
        kind: str,
        parent: Definition | None,
    ) -> tuple[Definition, Node] | None:
        """A Lua function that ``M.C.f`` or ``M.C:m`` calls ``f`` or ``m``, inside ``M.C``."""
        if target is None or target.type not in _LUA_TARGETS:
            return None
        name = target.child_by_field_name("method") or target.child_by_field_name("field") or target
        table = target.child_by_field_name("table")
        definition = self._make(outer, inner, self._text(name), kind, parent)
        if table is not None:
            # A table function is absolute (`M.inner`), even inside another function (#220).
            definition.parent = self._text(table)
        return definition, inner

    def _go_receiver(self, node: Node) -> str:
        """The type a Go method is declared on: `Command` for `(c *Command)`, `List` for
        `(l List[T])`."""
        receiver = node.child_by_field_name("receiver")
        if receiver is None:
            return ""
        for parameter in receiver.named_children:
            kind = parameter.child_by_field_name("type")
            while kind is not None and kind.type in {"pointer_type", "generic_type"}:
                inner = kind.child_by_field_name("type")
                if inner is None:  # pointer_type keeps its type as the last named child
                    inner = kind.named_children[-1] if kind.named_children else None
                kind = inner
            if kind is not None and kind.type == "type_identifier":
                return self._text(kind)
        return ""

    def _function_variable(
        self, node: Node, parent: Definition | None
    ) -> tuple[Definition, Node] | None:
        """``const handler = (req) => {...}`` and ``M.setup = function() ... end``: a function
        bound to a single variable."""
        if self.grammar == "lua":
            return self._lua_function_value(node, parent)
        if self.grammar == "zig":
            return self._zig_type(node, parent)
        if self.grammar not in {"javascript", "typescript", "tsx"}:
            return None
        if node.type not in {"lexical_declaration", "variable_declaration"}:
            return None
        declarators = [c for c in node.named_children if c.type == "variable_declarator"]
        if len(declarators) != 1:
            return None
        value = declarators[0].child_by_field_name("value")
        if value is None or value.type not in {
            "arrow_function",
            "function_expression",
            "function",
            "generator_function",
            "class",
        }:
            return None
        name_node = declarators[0].child_by_field_name("name")
        name = self._text(name_node) if name_node is not None else "<anonymous>"
        kind = "class" if value.type == "class" else "function"
        return self._make(node, value, name, kind, parent), value

    def _zig_type(self, node: Node, parent: Definition | None) -> tuple[Definition, Node] | None:
        """``const Point = struct {...};`` is the struct ``Point``."""
        if node.type != "variable_declaration":
            return None
        # Only the value counts: `var state: struct {...} = ...` declares a variable.
        parts = node.children
        equals = next((i for i, c in enumerate(parts) if c.type == "="), len(parts))
        value = next((c for c in parts[equals + 1 :] if c.type in _ZIG_TYPES), None)
        name = next((c for c in node.named_children if c.type == "identifier"), None)
        if value is None or name is None:
            return None
        kind = _ZIG_TYPES[value.type]
        return self._make(node, value, self._text(name), kind, parent), value

    def _make(
        self, node: Node, inner: Node, name: str, kind: str, parent: Definition | None
    ) -> Definition:
        outer = node
        # Decorators and export keywords wrap the definition; its span starts with them.
        while outer.parent is not None and outer.parent.type in {
            "decorated_definition",
            "export_statement",
            "template_declaration",
            "implementation_definition",
        }:
            outer = outer.parent
        start = outer.start_point[0]
        doc_lines: list[str] = []
        sibling = self._above(outer, outer)
        expected = start - 1
        while sibling is not None and (
            sibling.type in _ATTACHED_TYPES
            or (self.grammar == "csharp" and sibling.type == "documentation_comment")
            # A Julia docstring is a string literal directly above its definition.
            or (self.grammar == "julia" and sibling.type == "string_literal")
            or (
                self.grammar == "elixir"
                and sibling.type == "unary_operator"
                and (self._elixir_attribute(sibling) or ("", ""))[0]
                in {
                    "doc",
                    "moduledoc",
                    "spec",
                    "impl",
                    "deprecated",
                    "type",
                    "typep",
                    "callback",
                    "macrocallback",
                    "optional_callbacks",
                    "behaviour",
                    "derive",
                }
            )
        ):
            # tree-sitter-rust ends `///` and `//!` comments at column 0 of the next line.
            end_row = sibling.end_point[0] - (sibling.end_point[1] == 0)
            if self.grammar == "csharp":
                # `#if X`, `[Obsolete]` and `#endif` may stand between the two.
                while end_row < expected and _CSHARP_IF_RE.match(self.lines[expected].encode()):
                    expected -= 1
                if self._code_before(sibling):
                    break  # `int y; /// about y` is about its own line
            if end_row != expected:
                break  # a blank line separates it from the definition
            if any(c.type == "inner_doc_comment_marker" for c in sibling.children):
                break  # `//!` and `/*! */` document the file or module around them
            if self.grammar == "zig" and self._text(sibling).startswith("//!"):
                break  # the same in Zig
            if self.grammar == "elixir" and sibling.type == "unary_operator":
                attribute = self._elixir_attribute(sibling)
                if attribute is not None:
                    attribute_name, text = attribute
                    if attribute_name in {"doc", "moduledoc"} and text:
                        doc_lines.insert(0, text)
            elif sibling.type == "string_literal":
                content = next((c for c in sibling.named_children if c.type == "content"), None)
                doc_lines.insert(0, self._text(content).strip() if content is not None else "")
            else:
                doc_lines.insert(0, self._text(sibling).rstrip())
            start = sibling.start_point[0]
            expected = start - 1
            sibling = self._above(sibling, outer)
        docstring = self._python_docstring(inner) if self.grammar == "python" else ""
        if not docstring:
            docstring = "\n".join(line for line in doc_lines if not line.startswith("#["))
        return Definition(
            name=name,
            kind=kind,
            start_line=start + 1,
            end_line=outer.end_point[0] + 1,
            signature=self._signature(node, inner),
            docstring=docstring.strip()[:_DOC_CHARS],
            parent=parent.qualified_name if parent else "",
            code_line=outer.start_point[0] + 1,
        )

    def _above(self, node: Node, definition: Node) -> Node | None:
        """What comes before ``node``, which is ``definition`` or a comment above it. In Scala code
        without braces, the comments above a definition are inside the one before it."""
        sibling = node.prev_named_sibling
        if self.grammar != "scala" or sibling is None:
            return sibling
        if sibling.type in _ATTACHED_TYPES:
            inside = sibling.parent != definition.parent
            return None if inside and not _comment_outside(sibling, definition) else sibling
        last = _last_leaf(sibling)
        return last if _comment_outside(last, definition) else None

    # --- names, signatures, docs ----------------------------------------------------------

    def _name(self, node: Node) -> str | None:
        if self.grammar == "dart" and node.type == "method_signature":
            for child in node.named_children:
                if child.type in {
                    "function_signature",
                    "getter_signature",
                    "setter_signature",
                    "constructor_signature",
                    "factory_constructor_signature",
                    "operator_signature",
                }:
                    return self._name(child)
        if self.grammar == "dart" and node.type in {
            "constructor_signature",
            "constant_constructor_signature",
            "factory_constructor_signature",
            "redirecting_factory_constructor_signature",
        }:
            idents = [self._text(c) for c in node.named_children if c.type == "identifier"]
            return idents[-1] if idents else None
        if self.grammar == "dart" and node.type == "operator_signature":
            for c in node.named_children:
                if c.type in {
                    "binary_operator",
                    "tilde_operator",
                    "assignment_operator",
                } or c.type.endswith("_operator"):
                    return f"operator{self._text(c)}"
            return "operator"
        if self.grammar == "julia" and node.type in {"function_definition", "macro_definition"}:
            return self._julia_signature_name(node)
        if self.grammar == "julia" and node.type in {
            "struct_definition",
            "abstract_definition",
            "primitive_definition",
        }:
            # The name heads the type head: `struct Foo{T} <: Bar` is Foo.
            head = next((c for c in node.named_children if c.type == "type_head"), None)
            ident = self._first_identifier(head) if head is not None else None
            return self._text(ident) if ident is not None else None
        if self.grammar == "objc" and node.type in {"method_declaration", "method_definition"}:
            parts: list[str] = []
            for child in node.named_children:
                if child.type != "identifier":
                    continue
                has_parameter = (
                    child.next_named_sibling is not None
                    and child.next_named_sibling.type == "method_parameter"
                )
                if not has_parameter:
                    if not parts:
                        parts.append(self._text(child))
                    break
                parts.append(f"{self._text(child)}:")
            return "".join(parts) or None
        if node.type in {"constructor_definition", "fallback_receive_definition"}:
            return self._text(node.children[0])  # Solidity: `constructor`, `receive`, `fallback`
        if node.type == "impl_item":  # Rust: the implementing type, not the trait or generics
            return self._rust_type_name(node.child_by_field_name("type"))
        if node.type == "type_declaration":  # Go: the name lives in the type_spec
            for spec in node.named_children:
                if spec.type in {"type_spec", "type_alias"}:
                    name_node = spec.child_by_field_name("name")
                    return self._text(name_node) if name_node else None
        if node.type == "function_definition" and self.grammar in {"c", "cpp", "objc"}:
            ident = _find_declarator_identifier(node)
            if ident is not None:
                return self._text(ident)
        if node.type in {"struct_specifier", "union_specifier", "enum_specifier"}:
            name_node = node.child_by_field_name("name")
            if name_node is None and node.parent is not None:
                # typedef struct { ... } Name;
                declarator = node.parent.child_by_field_name("declarator")
                return self._text(declarator) if declarator is not None else None
            return self._text(name_node) if name_node is not None else None
        name_node = node.child_by_field_name("name")
        if name_node is not None:
            return self._text(name_node)
        for child in node.named_children:  # Kotlin, Swift extensions, …
            if child.type.endswith("identifier") or child.type in {"constant", "user_type"}:
                return self._text(child)
        return None

    def _rust_type_name(self, node: Node | None) -> str | None:
        """``Foo`` for ``Foo``, ``Foo<T>``, ``&'a Foo``, ``io::Foo`` or ``[Foo]``."""
        while node is not None and node.type not in {"type_identifier", "primitive_type"}:
            if node.type == "scoped_type_identifier":
                node = node.child_by_field_name("name")
            elif node.type in {"generic_type", "reference_type", "pointer_type"}:
                node = node.child_by_field_name("type")
            elif node.type in {"array_type", "slice_type"}:
                node = node.child_by_field_name("element") or (
                    node.named_children[0] if node.named_children else None
                )
            else:
                return None
        return self._text(node) if node is not None else None

    def _signature(self, node: Node, inner: Node) -> str:
        if self.grammar == "elixir":
            do_block = next(
                (child for child in node.named_children if child.type == "do_block"), None
            )
            if do_block is not None:
                raw = self.source[node.start_byte : do_block.start_byte + len(b"do")]
                text = _WS_RE.sub(" ", raw.decode("utf-8", errors="replace").strip())
                text = re.sub(r"\(\s+", "(", text)
                return re.sub(r"\s+\)", ")", text)[:_SIGNATURE_CHARS]
        body = inner.child_by_field_name("body")
        if body is None and self.grammar == "objc" and node.type == "method_definition":
            body = next(
                (child for child in node.named_children if child.type == "compound_statement"), None
            )
        if self.grammar == "objc" and node.type == "method_declaration":
            raw = self.source[node.start_byte : node.end_byte]
        elif body is not None and body.start_byte > node.start_byte:
            raw = self.source[node.start_byte : body.start_byte]
        else:
            raw = self.source[node.start_byte : node.end_byte].split(b"\n", 1)[0]
        text = raw.decode("utf-8", errors="replace").strip().rstrip("{(:=>").strip()
        return _WS_RE.sub(" ", text)[:_SIGNATURE_CHARS]

    def _python_docstring(self, node: Node) -> str:
        body = node.child_by_field_name("body")
        if body is None or not body.named_children:
            return ""
        first = body.named_children[0]
        if first.type == "expression_statement" and first.named_children:
            string_node = first.named_children[0]
            if string_node.type == "string":
                return _clean_python_docstring(self._text(string_node))
        return ""

    # --- references and imports -----------------------------------------------------------

    def _dart_receiver(self, cur: Node | None) -> str:
        parts: list[str] = []
        while cur is not None and cur.type == "selector":
            if not any(c.type == "type_arguments" for c in cur.named_children):
                parts.append(self._text(cur).lstrip("?."))
            cur = cur.prev_named_sibling
        if cur is not None:
            parts.append(self._text(cur))
        return ".".join(reversed(parts))

    def _dart_reference(self, node: Node) -> None:
        qualifier = ""
        if node.type in {"const_object_expression", "new_expression"}:
            parts = [
                self._text(c)
                for c in node.named_children
                if c.type in {"type_identifier", "identifier"}
            ]
            if not parts:
                return
            name = parts.pop()
            qualifier = ".".join(parts)
        elif node.type in {"initializer_list_entry", "redirection"}:
            parts = [
                self._text(c)
                for c in node.named_children
                if c.type in {"super", "this", "identifier"}
            ]
            if not parts:
                return  # Field initializer calls are visited as ordinary selectors.
            name = parts.pop()
            qualifier = ".".join(parts)
        elif node.type == "cascade_section":
            if len(node.named_children) < 2 or node.named_children[1].type != "argument_part":
                return
            name = self._text(node.named_children[0])
            prev = node.prev_named_sibling
            while prev is not None and prev.type == "cascade_section":
                prev = prev.prev_named_sibling
            qualifier = self._dart_receiver(prev)
        else:
            if not any(c.type == "argument_part" for c in node.named_children):
                return
            prev = node.prev_named_sibling
            if prev is None or prev.type not in {"identifier", "selector"}:
                return
            name = self._text(prev).lstrip("?.")
            if prev.type == "selector":
                qualifier = self._dart_receiver(prev.prev_named_sibling)
        if _IDENT_RE.fullmatch(name):
            # Whitespace inside a Dart string is part of its value, including in expressions.
            if "'" not in qualifier and '"' not in qualifier:
                qualifier = _WS_RE.sub("", qualifier)
            self.references.append(Reference(name, qualifier[:80], node.start_point[0] + 1))

    def _reference(self, node: Node) -> None:
        if self.grammar == "julia":
            # The name in `function greet(...)` or `greet(x)::Int = ...`: the call sits
            # under a signature (possibly through `where`/`::` wrappers), never a call site.
            head: Node | None = node
            while (
                head is not None
                and head.parent is not None
                and head.parent.type in {"where_expression", "typed_expression"}
            ):
                head = head.parent
            if head is not None and head.parent is not None and head.parent.type == "signature":
                return
            if (
                head is not None
                and head.parent is not None
                and head.parent.type == "assignment"
                and head.parent.named_children
                and head.parent.named_children[0] == head
            ):
                return  # a name being defined, not a call
        if self.language == "ocaml":
            return self._ocaml_reference(node)
        if self.grammar == "dart":
            return self._dart_reference(node)
        if self.grammar == "solidity":
            return self._solidity_reference(node)
        if self.grammar == "elixir":
            return self._elixir_reference(node)
        if self.grammar == "scala":
            return self._scala_reference(node)
        callee: Node | None
        if node.type == "message_expression":  # Objective-C: `[receiver doThing:value]`
            callee = node
        elif node.type == "command":  # bash: `name args`
            callee = node.child_by_field_name("name")
        elif node.type in {"member_call_expression", "scoped_call_expression"}:
            callee = node  # PHP: name and object are fields of the call itself
        elif node.type in {"new_expression", "object_creation_expression"}:
            callee = node.child_by_field_name("constructor") or node.child_by_field_name("type")
        elif node.type == "method_invocation":  # Java: object.name(...)
            callee = node
        elif node.type == "call" and self.grammar == "ruby":
            callee = node
        else:
            callee = node.child_by_field_name("function") or node.child_by_field_name("macro")
            if callee is None and node.named_children:  # Kotlin, Swift: callee is the first child
                callee = node.named_children[0]
        if callee is None:
            return
        if (
            self.grammar == "zig"
            and callee.type == "field_expression"
            and callee.child_by_field_name("object") is None
        ):
            return self._zig_short_call(node, callee)
        name, qualifier = self._callee_parts(callee, node)
        if self.grammar == "zig" and qualifier and self._zig_local_std(node, qualifier):
            return
        if name:
            self.references.append(Reference(name, qualifier, node.start_point[0] + 1))

    def _elixir_reference(self, node: Node) -> None:
        """`helper(x)` and `MyApp.Util.run(x)`; `def`-like calls are definitions, not references."""
        target = node.child_by_field_name("target")
        if target is None:
            return
        if target.type == "identifier" and self._text(target) in _ELIXIR_NOT_CALLS:
            return
        if target.type == "dot":
            arguments = next((c for c in node.named_children if c.type == "arguments"), None)
            if arguments is None:
                left = target.child_by_field_name("left")
                if left is None or not (
                    left.type == "alias"
                    or (left.type == "identifier" and self._text(left) == "__MODULE__")
                ):
                    return
        name, qualifier = self._callee_parts(target, node)
        if name:
            self.references.append(Reference(name, qualifier, node.start_point[0] + 1))

    def _elixir_capture_reference(self, node: Node) -> None:
        """`&format/1`: a local function capture is a call to `format`."""
        if not self._text(node).startswith("&"):
            return
        for child in node.named_children:
            if child.type != "binary_operator":
                continue
            operator = child.child_by_field_name("operator")
            if operator is None or self._text(operator) != "/":
                continue
            target = child.child_by_field_name("left")
            arity = child.child_by_field_name("right")
            if target is None or target.type != "identifier":
                continue
            if arity is None or arity.type != "integer":
                continue
            name = self._text(target)
            if _ELIXIR_IDENT_RE.fullmatch(name):
                self.references.append(Reference(name, "", node.start_point[0] + 1))

    def _solidity_reference(self, node: Node) -> None:
        """``f()``, ``token.f()``, ``new C()``, ``emit E()``, ``revert E()`` and modifiers. A
        variable or a cast in front is recorded as its type: ``IERC20.f`` for ``token.f()``."""
        callee = _solidity_callee(node)
        if callee is None:
            return
        qualifier, _, name = self._text(callee).rpartition(".")
        if callee.type == "member_expression":
            name = self._text(callee.child_by_field_name("property"))
            owner = callee.child_by_field_name("object")
            owner = owner and _unwrapped(owner)
            # The grammar reads `x || super.f()` as `(x || super).f()`.
            while owner is not None and owner.type in {
                "binary_expression",
                "unary_expression",
                "ternary_expression",
            }:
                owner = _unwrapped(owner.named_children[-1])
            if owner is not None and owner.type == "call_expression":
                qualifier = self._text(_solidity_callee(owner))  # `IERC20(a).f()`
            else:
                qualifier = self._solidity_type(node, self._text(owner))
        if _IDENT_RE.fullmatch(name):
            self.references.append(Reference(name, qualifier[:80], node.start_point[0] + 1))

    def _solidity_type(self, node: Node, name: str) -> str:
        """The type the variable ``name`` is declared with around ``node``, or ``name`` itself."""
        for scope in self._around(node):
            nodes = list(scope.named_children)
            for n in nodes:
                if n.type in {
                    "statement",
                    "variable_declaration_statement",
                    "variable_declaration_tuple",
                    "return_type_definition",
                }:
                    nodes.extend(n.named_children)
                elif (
                    n.type in {"parameter", "variable_declaration", "state_variable_declaration"}
                    and self._text(n.child_by_field_name("name")) == name
                ):
                    return self._text(n.child_by_field_name("type"))
        return name

    def _scala_reference(self, node: Node) -> None:
        """``f(x)``, ``a.f[Int](x)``, ``new Foo[Int](x)`` and ``xs foreach f``."""
        name_node: Node | None
        qualifier_node: Node | None = None
        if node.type == "infix_expression":
            name_node = node.child_by_field_name("operator")
            qualifier_node = node.child_by_field_name("left")
        elif node.type == "instance_expression":
            # The first child is the type, or the body of `new { ... }`.
            name_node = node.named_children[0] if node.named_children else None
            while name_node is not None and name_node.type in {
                "compound_type",  # Foo with Bar
                "applied_constructor_type",  # Foo(x), before a `with`
                "generic_type",  # Foo[Int]
            }:
                name_node = name_node.named_children[0]
            if name_node is not None and name_node.type == "stable_type_identifier":  # a.b.Foo
                qualifier_node, name_node = (
                    name_node.named_children[0],
                    name_node.named_children[-1],
                )
        else:
            name_node = node.child_by_field_name("function")
            if name_node is not None and name_node.type == "generic_function":
                name_node = name_node.child_by_field_name("function")
            if name_node is not None and name_node.type == "field_expression":
                qualifier_node = name_node.child_by_field_name("value")
                name_node = name_node.child_by_field_name("field")
        if name_node is None or name_node.type not in {"identifier", "type_identifier"}:
            return  # an operator, or a call on a call's result: `fold(0)(f)`
        name = self._text(name_node)
        if name in {"this", "super"} or not _IDENT_RE.fullmatch(name):
            return
        qualifier = _WS_RE.sub("", self._text(qualifier_node))[:80]
        self.references.append(Reference(name, qualifier, name_node.start_point[0] + 1))

    def _zig_local_std(self, call: Node, qualifier: str) -> bool:
        """Whether ``list`` in ``list.append()`` is a variable or parameter from the standard
        library: by its written type (``allocator: std.mem.Allocator``), or by the value a
        function's own declaration has (``const log = std.log.scoped(.x);``). Zig forbids
        shadowing, so the innermost scope that declares the name decides."""
        root, _, rest = qualifier.partition(".")
        if not self._zig_std and b'@import("std")' not in self.source:
            return False
        for scope in self._around(call):
            if scope.type not in _ZIG_SCOPES:
                continue
            names = self._zig_scopes.get(scope.id)
            if names is None:
                names = self._zig_scopes[scope.id] = self._zig_scope(scope)
            if root in names:
                project_type = names[root]
                # `items: std.ArrayList(Item)`: `items.append()` is the library's, but
                # `items.items[0].check()` may be `Item`'s.
                return project_type is not None and not (rest and project_type)
        return False

    def _zig_scope(self, scope: Node) -> dict[str, bool | None]:
        """The names ``scope`` declares. ``None``: not from the standard library. Otherwise,
        whether the declaration also names a type of the project."""
        names: dict[str, bool | None] = {}
        if scope.type == "function_declaration":
            for child in scope.named_children:
                if child.type != "parameters":
                    continue
                for parameter in child.named_children:
                    name = parameter.child_by_field_name("name")
                    if name is not None:
                        declared = parameter.child_by_field_name("type")
                        names[self._text(name)] = self._zig_std_use(declared)
            return names
        for node in scope.named_children:
            if node.type != "variable_declaration":
                continue
            parts = node.children
            identifier = next((c for c in parts if c.type == "identifier"), None)
            if identifier is None:
                continue
            declared = node.child_by_field_name("type")
            if declared is not None:
                names[self._text(identifier)] = self._zig_std_use(declared)
                continue
            equals = next((i for i, c in enumerate(parts) if c.type == "="), None)
            # A container's own `const` without a type is followed as an import instead.
            if equals is None or (
                scope.type != "block" and not any(c.type == "var" for c in parts)
            ):
                names[self._text(identifier)] = None
                continue
            value: Node | None = parts[equals + 1]
            while value is not None and value.type in {
                "try_expression",
                "catch_expression",
                "binary_expression",  # `std.x() orelse return`
            }:
                value = value.named_children[0] if value.named_children else None
            # `std.json.parseFromSliceLeaky(Config, ...)` returns the project's `Config`.
            if (
                value is not None
                and value.type == "call_expression"
                and self._zig_names_type(value)
            ):
                names[self._text(identifier)] = None
                continue
            names[self._text(identifier)] = self._zig_std_use(value)
        return names

    def _zig_std_use(self, node: Node | None) -> bool | None:
        """For a written type or a value: ``None`` when it isn't the standard library's, else
        whether it is given a type of the project (``std.ArrayList(Item)``)."""
        project_type = False
        while node is not None:
            if node.type in {"nullable_type", "pointer_type", "error_union_type"}:
                node = node.named_children[-1] if node.named_children else None
            elif node.type == "field_expression":
                node = node.child_by_field_name("object")
            elif node.type == "call_expression":
                project_type = project_type or self._zig_names_type(node)
                node = node.child_by_field_name("function")
            else:
                break
        if node is None:
            return None
        root = self._text(node)
        return project_type if root in self._zig_std or root == '@import("std")' else None

    def _zig_names_type(self, call: Node) -> bool:
        """Whether an argument of ``call`` names a type that may be the project's: ``Item``,
        ``*const lib.Item``. Not ``gobject.Value``, from ``std`` or a package named in an import."""
        outside = {i.name for i in self.imports if not i.module.endswith(".zig")}
        function = call.child_by_field_name("function")
        pending = [child for child in call.named_children if child != function]
        while pending:
            node = pending.pop()
            if node.type == "field_expression" and self._text(node).partition(".")[0] in outside:
                continue
            if node.type == "identifier" and self._text(node)[:1].isupper():
                return True
            pending.extend(node.named_children)
        return False

    def _zig_short_call(self, call: Node, callee: Node) -> None:
        """``const list: List = .init(gpa);`` calls ``List.init``, and ``return .init(gpa);``
        calls the ``init`` of the function's return type. Without a type written in one of those
        places, ``.init()`` could be any type's, so it is not recorded."""
        value = call
        holder: Node | None = None
        around = self._around(call)
        for depth, outer in enumerate(around):
            # `try .init()` and `.init() orelse return`; not the fallback in `other orelse .init()`.
            if outer.type not in {"try_expression", "catch_expression"} and not (
                outer.type == "binary_expression"
                and outer.child_by_field_name("left") == value
                and any(c.type == "orelse" for c in outer.children)
            ):
                holder = outer
                break
            value = outer
        if holder is not None and holder.type == "return_expression":
            holder = next((n for n in around[depth:] if n.type == "function_declaration"), None)
        elif holder is not None and holder.type not in {"variable_declaration", "container_field"}:
            return
        if holder is None:
            return
        declared = holder.child_by_field_name("type")
        while declared is not None and declared.type in {
            "nullable_type",
            "pointer_type",
            "error_union_type",
            "call_expression",  # a generic type: `std.ArrayList(u8)`
        }:
            field_name = "function" if declared.type == "call_expression" else None
            declared = (
                declared.child_by_field_name(field_name)
                if field_name
                else (declared.named_children[-1] if declared.named_children else None)
            )
        if declared is None:
            return
        qualifier = self._text(declared)
        if qualifier == "@This":
            qualifier = "Self"
        elif declared.type not in {"identifier", "field_expression"}:
            return
        name = self._text(callee.child_by_field_name("member"))
        if _IDENT_RE.fullmatch(name):
            qualifier = _WS_RE.sub("", qualifier)[:80]
            self.references.append(Reference(name, qualifier, call.start_point[0] + 1))

    def _zig_imports(self, root: Node) -> None:
        """``const x = @import("x.zig");`` and the names made from it (``const T = x.T;``,
        ``const testing = std.testing;``). Zig declarations have no order, so aliases are
        followed until no more are found."""
        declarations: list[tuple[int, int, Node]] = []
        stack = [(root, 0)]
        while stack:
            node, depth = stack.pop()
            if node.type == "variable_declaration":
                declarations.append((depth, node.start_byte, node))
            inside = node.type == "block"
            stack.extend((child, depth + inside) for child in node.named_children)
        bound: dict[str, tuple[str, str]] = {}
        aliases: list[tuple[str, str, list[str], bool]] = []
        for depth, _, node in sorted(declarations, key=lambda item: item[:2]):  # outermost first
            parts = node.children
            equals = next((i for i, c in enumerate(parts) if c.type == "="), None)
            if equals is None or equals + 1 >= len(parts) or any(c.type == "var" for c in parts):
                continue
            name = next((self._text(c) for c in parts[:equals] if c.type == "identifier"), "")
            value: Node | None = parts[equals + 1]
            path: list[str] = []
            called = False
            while value is not None and value.type in {"field_expression", "call_expression"}:
                if value.type == "call_expression":
                    called = True
                    value = value.child_by_field_name("function")
                else:
                    path.insert(0, self._text(value.child_by_field_name("member")))
                    value = value.child_by_field_name("object")
            # A call's result is followed only for a container's own `const`: a type made by a
            # generic function (`const Map = lib.Map(u8);`), or a value from the standard
            # library (`const log = std.log.scoped(.x);`).
            if not name or value is None or (called and depth):
                continue
            if value.type == "identifier":
                aliases.append((name, self._text(value), path, called))
            elif value.type == "builtin_function" and self._text(value).startswith("@import"):
                text = self._text(value)
                module = text.partition('"')[2].rpartition('"')[0]
                if module and (not called or name[:1].isupper() or module == "std"):
                    bound.setdefault(name, (module, ".".join(path)))
        found = True
        while found:
            found = False
            for name, base, path, called in aliases:
                if name not in bound and base in bound:
                    module, original = bound[base]
                    if called and not name[:1].isupper() and module != "std":
                        continue  # any other function's result could be any type
                    bound[name] = (module, ".".join(p for p in [original, *path] if p))
                    found = True
        self.imports.extend(Import(name, *target) for name, target in bound.items())

    def _around(self, node: Node) -> list[Node]:
        """The nodes ``node`` is inside, innermost first. Following ``node.parent`` up instead
        searches from the root for each one, far too slow for every call in a deep file."""
        around: list[Node] = []
        outer: Node | None = self.root
        while outer is not None and outer != node:
            around.append(outer)
            outer = outer.child_with_descendant(node)
        around.reverse()
        return around

    def _ocaml_reference(self, node: Node) -> None:
        """``f x``, ``Foo.f x``, ``obj#f x``, ``x |> f`` and ``f @@ x``."""
        operator = self._text(node.child_by_field_name("operator"))
        side = {"": "function", "|>": "right", "@@": "left"}.get(operator, "")
        callee = node.child_by_field_name(side)
        if callee is None or callee.type not in {"value_path", "method_invocation"}:
            return
        if callee.type == "method_invocation":
            name = self._text(callee.child_by_field_name("method"))
            qualifier = self._text(callee.child_by_field_name("object")).rpartition(".")[2]
            if qualifier == self._ocaml_self(node):
                qualifier = "self"
        else:
            qualifier, _, name = self._text(callee).rpartition(".")
            if self._ocaml_local(node, qualifier.split(".")[0] or name):
                return  # a parameter or a local name, so not a definition the table knows
        self.references.append(Reference(name, qualifier[:80], callee.start_point[0] + 1))

    def _ocaml_self(self, node: Node) -> str:
        """What the object around ``node`` calls itself: ``this`` in ``object (this) ... end``."""
        scope = next((n for n in self._around(node) if n.type == "object_expression"), None)
        return self._text(scope.child_by_field_name("self")) if scope is not None else ""

    def _ocaml_local(self, node: Node, name: str) -> bool:
        """Whether a parameter, a functor's parameter, a ``match`` case or a ``let ... in`` around
        ``node`` binds ``name``."""
        inner = node
        for scope in self._around(node):
            binders: list[Node | None] = []
            if scope.type == "match_case":
                binders = [scope.child_by_field_name("pattern")]
            elif scope.type == "let_expression":
                let = scope.named_children[0]
                # `let f = f x in`: the second `f` is the one outside, unless it's `let rec`.
                if let != inner or any(c.type == "rec" for c in let.children):
                    binders = [
                        b if b.type == "module_binding" else b.child_by_field_name("pattern")
                        for b in let.named_children
                    ]
            elif scope.type not in {"structure", "compilation_unit"}:
                binders = [c for c in scope.named_children if c.type.endswith("parameter")]
            if any(
                name == self._text(n) for b in binders if b is not None for n in _ocaml_names(b)
            ):
                return True
            inner = scope
        return False

    def _code_before(self, node: Node) -> bool:
        """Whether something else stands before ``node`` on its first line."""
        return bool(self.source[node.start_byte - node.start_point[1] : node.start_byte].strip())

    def _csharp_conditional_callee(self, callee: Node, call: Node) -> str:
        """The whole callee of a C# call after ``?.``. Since tree-sitter-c-sharp 0.25, the object of
        ``a?.b.C()`` is on the ``?.`` expression around the call, and ``callee`` is only ``.b.C``."""
        start = self._csharp_object_start(call)
        return self._text(callee) if start is None else self._slice(start, callee.end_byte)

    def _csharp_object_start(self, node: Node) -> int | None:
        """Where the object before the outermost ``?.`` around ``node`` starts. Each step is kept,
        so a long chain of calls is climbed once and not once per call."""
        climbed: list[tuple[int, int | None]] = []
        while node.id not in self._csharp_starts:
            outer = node.parent
            if outer is None or outer.type not in _CSHARP_CHAIN_TYPES:
                climbed.append((node.id, None))
                break
            after = (
                outer.type == "conditional_access_expression"
                and outer.child_by_field_name("condition") != node
            )
            climbed.append((node.id, outer.start_byte if after else None))
            node = outer
        start = self._csharp_starts.get(node.id)
        for node_id, own in reversed(climbed):
            start = own if start is None else start
            self._csharp_starts[node_id] = start
        return start

    def _callee_parts(self, callee: Node, call: Node) -> tuple[str, str]:
        if call.type == "message_expression":
            methods = call.children_by_field_name("method")
            name = "".join(
                self._text(method) + (":" if method.next_sibling.type == ":" else "")
                for method in methods
                if method.next_sibling is not None
            )
            receiver = call.child_by_field_name("receiver")
            qualifier = self._text(receiver) if receiver is not None else ""
            if qualifier == "super":
                return "", ""  # The superclass is not known, so this cannot be linked safely.
            if receiver is not None and receiver.type == "message_expression":
                inner_receiver = receiver.child_by_field_name("receiver")
                inner_methods = receiver.children_by_field_name("method")
                if (
                    inner_receiver is not None
                    and inner_receiver.type == "identifier"
                    and self._text(inner_receiver)[:1].isupper()
                    and [self._text(method) for method in inner_methods] in [["alloc"], ["new"]]
                ):
                    qualifier = self._text(inner_receiver)
            return name, _WS_RE.sub("", qualifier)[:80]
        if call.type == "method_call_expression" and self.grammar == "perl":
            # Perl: `$obj->greet(...)`, `Foo->new`. The invocant is the qualifier; symbols
            # linking decides whether it names a known package (see storage/symbols).
            name = self._text(call.child_by_field_name("method"))
            if name.startswith("$"):
                return "", ""  # The method name is only known at runtime.
            qualifier = self._text(call.child_by_field_name("invocant")).replace("::", ".")
        elif callee is call:  # name/object stored as fields on the call (Java, PHP, Ruby)
            name_node = call.child_by_field_name("name") or call.child_by_field_name("method")
            obj = (
                call.child_by_field_name("object")
                or call.child_by_field_name("scope")
                or call.child_by_field_name("receiver")
            )
            name = self._text(name_node) if name_node is not None else ""
            qualifier = self._text(obj) if obj is not None else ""
        else:
            if callee.type == "method_index_expression":  # Lua: `obj:m()` calls ``m`` on ``obj``
                return (
                    self._text(callee.child_by_field_name("method")),
                    self._text(callee.child_by_field_name("table"))[:80],
                )
            text = self._text(callee)
            if self.grammar == "csharp" and text.startswith((".", "[")):
                text = self._csharp_conditional_callee(callee, call)
            for separator in ("?.", "::", "->", "!."):
                text = text.replace(separator, ".")
            qualifier, _, name = text.rpartition(".")
        name = name.strip().lstrip("$")
        if self.grammar == "julia":
            name = name.lstrip(":").split("{", 1)[0]  # `Base.:+`, `Foo{T}(x)`
            if not _JULIA_IDENT_RE.fullmatch(name) and not re.fullmatch(r"[^\w\s]+", name):
                return "", ""
        elif self.grammar == "elixir":
            if _ELIXIR_IDENT_RE.fullmatch(name) is None:
                return "", ""
        elif _IDENT_RE.fullmatch(name) is None:
            return "", ""
        qualifier = _WS_RE.sub("", qualifier).lstrip("$")[:80]
        return name, qualifier

    def _is_import(self, node: Node) -> bool:
        if self.grammar == "elixir":
            if node.type != "call":
                return False
            target = node.child_by_field_name("target")
            return (
                target is not None
                and target.type == "identifier"
                and self._text(target) in {"alias", "import"}
            )
        if self.grammar == "dart":
            return node.type in {"import_or_export", "part_directive"}
        return node.type in {
            "import_statement",
            "import_from_statement",
            "import_spec",
            "import_declaration",
            "open_module",
            "include_module",
            "local_open_expression",
        }

    def _import(self, node: Node) -> None:
        if self.grammar == "elixir":
            self._elixir_import(node)
        elif self.grammar == "python":
            self._python_import(node)
        elif self.grammar in {"javascript", "typescript", "tsx"}:
            self._js_import(node)
        elif self.language == "ocaml":  # `open` or `include Foo`, `let open Foo in`, `Foo.(...)`
            opened = next((c for c in node.named_children if c.type == "module_path"), None)
            module = self._text(opened)
            if module and not self._ocaml_local(node, module.split(".")[0]):
                # In effect from here to the end of what holds it, so the lines are kept.
                scope = node if node.type == "local_open_expression" else node.parent or node
                start, end = node.start_point[0] + 1, scope.end_point[0] + 1
                self.imports.append(Import(module, module, "*", start, end))
        elif node.type == "import_spec":  # Go
            path = node.child_by_field_name("path")
            alias = node.child_by_field_name("name")
            module = self._text(path).strip('"`') if path is not None else ""

            if alias is not None:
                name = self._text(alias)
            else:
                name = module.rsplit("/", 1)[-1]

                if re.fullmatch(r"v([2-9]|\d{2,})", name):
                    parts = module.rsplit("/", 2)
                    if len(parts) >= 2:
                        name = parts[-2]

                name = re.sub(r"\.v\d+$", "", name)

            if module:
                self.imports.append(Import(name, module))
        elif node.type == "import_declaration" and self.grammar == "java":
            text = self._text(node).removeprefix("import").removesuffix(";").strip()
            text = text.removeprefix("static ").strip()
            module, _, name = text.rpartition(".")
            if name and name != "*":
                self.imports.append(Import(name, module, name))
        elif self.grammar == "scala":
            self._scala_import(node)
        elif self.grammar == "dart" and node.type == "part_directive":
            uri = next((c for c in node.named_children if c.type == "uri"), None)
            module = self._text(uri).strip("'\"")
            if module:
                self.imports.append(Import(f"part {module}", module))
        elif self.grammar == "dart" and node.type == "import_or_export":
            for child in node.named_children:
                if child.type == "library_export":
                    spec: Node | None = child
                elif child.type == "library_import":
                    spec = next(
                        (c for c in child.named_children if c.type == "import_specification"),
                        None,
                    )
                else:
                    continue
                if spec is None:
                    continue
                # Deferred imports have a direct URI. For conditional directives use the
                # default URI, not the platform conditions and alternative URIs.
                uri_node = next(
                    (c for c in spec.named_children if c.type in {"configurable_uri", "uri"}),
                    None,
                )
                if uri_node is not None and uri_node.type == "configurable_uri":
                    uri_node = next((c for c in uri_node.named_children if c.type == "uri"), None)
                if uri_node is None:
                    continue
                module = self._text(uri_node).strip("'\"")
                alias_node = next(
                    (c for c in spec.named_children if c.type == "identifier"),
                    None,
                )
                if module:
                    name = self._text(alias_node) if alias_node is not None else module
                    if child.type == "library_export":
                        # Keep exports distinct from imports of the same URI in storage.
                        name = f"export {module}"
                    self.imports.append(Import(name, module))

    def _python_import(self, node: Node) -> None:
        if node.type == "import_statement":
            for item in node.named_children:
                if item.type == "aliased_import":
                    module = self._text(item.child_by_field_name("name"))
                    alias = self._text(item.child_by_field_name("alias"))
                    self.imports.append(Import(alias, module))
                elif item.type == "dotted_name":
                    module = self._text(item)
                    self.imports.append(Import(module.split(".")[0], module))
            return
        module_node = node.child_by_field_name("module_name")
        module = self._text(module_node) if module_node is not None else ""
        for item in node.children_by_field_name("name"):
            if item.type == "aliased_import":
                original = self._text(item.child_by_field_name("name"))
                alias = self._text(item.child_by_field_name("alias"))
                self.imports.append(Import(alias, module, original))
            else:
                original = self._text(item)
                self.imports.append(Import(original.split(".")[-1], module, original))

    def _scala_packages(self, node: Node, outer: str = "") -> list[str]:
        """The full name of each package declared in ``node``. `package a` followed by `package b`,
        or holding it, gives `a` and `a.b`, and so does `package object b` in `a`."""
        packages: list[str] = []
        for child in node.named_children:
            if child.type not in {"package_clause", "package_object"}:
                continue
            name = _WS_RE.sub("", self._text(child.child_by_field_name("name")))
            package = f"{outer}.{name}" if outer else name
            packages.append(package)
            if child.type == "package_clause":
                body = child.child_by_field_name("body")
                if body is None:
                    outer = package  # holds the rest of the file
                else:
                    packages += self._scala_packages(body, package)
        return packages

    def _scala_import(self, node: Node) -> None:
        """``import a.b.Foo, c.{D, E => F}``. Wildcards and givens name nothing, so they're left
        out."""
        path: list[str] = []
        names: list[tuple[str, str]] = []  # (local name, original name)

        def add() -> None:
            if path and not names:  # `a.b.Foo`: the last part is the name
                names.append((path[-1], path.pop()))
            if path[:1] == ["_root_"]:
                del path[0]
            # `Shape.parse`: a member of an object in scope, whose package isn't written.
            if path and not path[0][:1].isupper():
                module = ".".join(path)
                self.imports.extend(
                    Import(name, module, original)
                    for name, original in names
                    if name not in {"_", "*"}
                )

        for child in node.children:
            if child.type == ",":
                add()
                path, names = [], []
            elif child.type in {"identifier", "operator_identifier"}:
                path.append(self._text(child))
            elif child.type in {
                "namespace_selectors",
                "namespace_wildcard",
                "as_renamed_identifier",
            }:
                items = child.named_children if child.type == "namespace_selectors" else [child]
                for item in items:
                    original = item.child_by_field_name("name") or item
                    alias = item.child_by_field_name("alias") or item
                    if original.type == "identifier" or item.type == "namespace_wildcard":
                        names.append((self._text(alias), self._text(original)))
                names = names or [("_", "_")]  # only givens: the path is still a module
            elif child.is_named and "comment" not in child.type:  # `a.b.given Foo`
                names.append(("_", "_"))
        add()

    def _js_import(self, node: Node) -> None:
        source = node.child_by_field_name("source")
        if source is None:
            return
        module = self._text(source).strip("'\"`")
        for clause in node.named_children:
            if clause.type != "import_clause":
                continue
            for item in clause.named_children:
                if item.type == "identifier":
                    self.imports.append(Import(self._text(item), module, "default"))
                elif item.type == "namespace_import":
                    for ident in item.named_children:
                        self.imports.append(Import(self._text(ident), module))
                elif item.type == "named_imports":
                    for spec in item.named_children:
                        if spec.type != "import_specifier":
                            continue
                        original = self._text(spec.child_by_field_name("name"))
                        alias_node = spec.child_by_field_name("alias")
                        alias = self._text(alias_node) if alias_node is not None else original
                        self.imports.append(Import(alias, module, original))

    def _text(self, node: Node | None) -> str:
        if node is None:
            return ""
        return self._slice(node.start_byte, node.end_byte)

    def _slice(self, start: int, end: int) -> str:
        return self.source[start:end].decode("utf-8", errors="replace")


def _csharp_root(parser: Parser, source: bytes) -> Node:
    """The syntax tree of a C# file with the code of every ``#if`` branch, or of the file as it is
    when that reads better."""
    code = _csharp_all_branches(source)
    root = parser.parse(code).root_node
    if root.has_error and code != source:
        plain = parser.parse(source).root_node
        if _error_count(plain) < _error_count(root):
            return plain
    return root


def _error_count(root: Node) -> int:
    count, nodes = 0, [root]
    while nodes:
        node = nodes.pop()
        if node.is_error or node.is_missing:
            count += 1
        elif node.has_error:
            nodes.extend(node.children)
    return count


def _csharp_all_branches(source: bytes) -> bytes:
    """``source`` with ``#if`` ... ``#endif`` lines blanked out, at the same length, so the grammar
    reads the code of every branch: since 0.25 it skips what follows ``#else``. A group stays as it
    is when a branch is only part of something, such as one of two headers for the same body."""
    code = bytearray(source)
    groups: list[tuple[list[tuple[int, int]], list[bool]]] = []
    for line in _CSHARP_IF_RE.finditer(source):
        if line[1] == b"if":
            groups.append(([line.span()], []))
            continue
        if not groups:
            continue
        lines, whole = groups[-1]
        whole.append(_csharp_whole(source[lines[-1][1] : line.start()]))
        lines.append(line.span())
        if line[1] == b"endif":
            groups.pop()
            # Without `#else`, this is the code the compiler sees when the symbol is defined.
            if len(whole) == 1 or all(whole):
                for start, end in lines:
                    code[start:end] = b" " * (end - start)
    return bytes(code)


def _csharp_whole(branch: bytes) -> bool:
    """Whether the code of an ``#if`` branch stands on its own: its brackets are closed, and it ends
    where a statement, a definition, an attribute or a list item ends."""
    text = _CSHARP_IF_RE.sub(b"", _CSHARP_TEXT_RE.sub(b" ", branch)).strip()
    if text and text[-1:] not in b";}],":
        return False
    opened = []
    for char in text:
        if char in b"([{":
            opened.append(char)
        elif char in b")]}" and (not opened or b")]}"[b"([{".index(opened.pop())] != char):
            return False
    return not opened


def _last_leaf(node: Node) -> Node:
    """The last thing written in ``node``: a comment, or a token such as a closing brace."""
    while node.type not in _ATTACHED_TYPES and node.child_count:
        last = node.child(node.child_count - 1)
        if last is None:
            break
        node = last
    return node


def _comment_outside(node: Node, definition: Node) -> bool:
    """Whether ``node`` is a comment indented no deeper than ``definition``, so not part of its
    body, wherever the grammar puts it."""
    return node.type in _ATTACHED_TYPES and node.start_point[1] <= definition.start_point[1]


def _unwrapped(node: Node) -> Node:
    """What a Solidity ``expression``, ``f{value: 1}`` or ``new C`` node holds."""
    while node.type in {"expression", "struct_expression", "new_expression"} and node.children:
        node = (node.named_children or node.children)[0]
    return node


def _solidity_callee(node: Node) -> Node | None:
    """What a Solidity call, ``emit``, ``revert`` or modifier names (none: a bare ``revert()``)."""
    for field_name in ("function", "name", "error"):
        callee = node.child_by_field_name(field_name)
        if callee is not None:
            return _unwrapped(callee)
    return node.named_children[0] if node.type == "modifier_invocation" else None


def _ocaml_names(pattern: Node) -> Iterator[Node]:
    """The names an OCaml pattern or parameter binds, without its types, labels and defaults."""
    stack = [pattern]  # not recursion: `a :: b :: ...` nests a level for each name
    while stack:
        pattern = stack.pop()
        inner = pattern.child_by_field_name("pattern")
        if pattern.type in {"value_name", "value_pattern"}:
            yield pattern
        elif pattern.type in {"module_parameter", "package_pattern", "module_binding"}:
            yield from pattern.named_children[:1]  # none in `module F () = ...`
        elif pattern.type == "field_pattern" and inner is None:  # `{name}` is `{name = name}`
            for path in pattern.named_children[:1]:
                yield from path.named_children[-1:]
        elif pattern.type in {"parameter", "field_pattern"} and inner is not None:
            stack.append(inner)
        else:
            stack.extend(reversed(pattern.named_children))


def _find_declarator_identifier(node: Node) -> Node | None:
    """Descend through C/C++ declarator nodes to find the function's identifier."""
    declarator = node.child_by_field_name("declarator")
    seen = 0
    while declarator is not None and seen < 8:
        if declarator.type in {"identifier", "field_identifier", "operator_name"}:
            return declarator
        nested = declarator.child_by_field_name("declarator")
        if nested is None:
            # qualified_identifier (Foo::bar) and similar: take the last identifier-ish leaf.
            for child in reversed(declarator.named_children):
                if child.type.endswith("identifier"):
                    return child
            return None
        declarator = nested
        seen += 1
    return None


def _clean_python_docstring(raw: str) -> str:
    """Strip surrounding quotes and prefixes from a Python string literal."""
    text = raw.strip()
    for prefix in ("r", "R", "u", "U", "b", "B", "f", "F"):
        if text.startswith(prefix):
            text = text[1:]
            break
    for quote in ('"""', "'''", '"', "'"):
        if text.startswith(quote) and text.endswith(quote) and len(text) >= 2 * len(quote):
            text = text[len(quote) : -len(quote)]
            break
    return text.strip()
