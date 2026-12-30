"""Symbol table: where things are defined, who calls what, which files depend on which.

:class:`SymbolStore` persists, per file, the definitions, call sites and imports the parser found
(SQLite, one database per repository, updated file by file on re-index). :class:`SymbolTable` is
its in-memory form, used to:

* find definitions by name (the exact-symbol retrieval channel);
* resolve a call site to the definition it calls: in the same file first, then through the
  file's imports (Python modules, relative JS/TS paths, Go packages, Java classes), then a name
  defined exactly once in the repository. Ambiguous names (``get``, ``run``, ``parse``) are left
  unresolved rather than linked to every function that happens to share the name, and so are
  calls on literals and standard-type methods (``value.length()``, ``entry.getKey()``) unless the
  object is named after the class that defines them;
* list a chunk's callees and callers (graph expansion at query time);
* build the file dependency graph that ranks files for the repo map.
"""

from __future__ import annotations

import heapq
import posixpath
import re
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from glowfin.ingestion.parser import OcamlBinding
from glowfin.languages import EXTENSION_LANGUAGES
from glowfin.storage.paths import symbols_db_path

_SCHEMA = """
CREATE TABLE IF NOT EXISTS defs (
    file TEXT NOT NULL, name TEXT NOT NULL, parent TEXT NOT NULL, kind TEXT NOT NULL,
    start INTEGER NOT NULL, end_line INTEGER NOT NULL, chunk_id TEXT, signature TEXT
);
CREATE INDEX IF NOT EXISTS idx_defs_file ON defs(file);
CREATE TABLE IF NOT EXISTS refs (
    file TEXT NOT NULL, chunk_id TEXT, name TEXT NOT NULL, qualifier TEXT NOT NULL,
    line INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_refs_file ON refs(file);
CREATE TABLE IF NOT EXISTS imports (
    file TEXT NOT NULL, name TEXT NOT NULL, module TEXT NOT NULL, original TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_imports_file ON imports(file);
CREATE TABLE IF NOT EXISTS opens (
    file TEXT NOT NULL, module TEXT NOT NULL, start INTEGER NOT NULL, end_line INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_opens_file ON opens(file);
CREATE TABLE IF NOT EXISTS ocaml_bindings (
    file TEXT NOT NULL, kind TEXT NOT NULL, name TEXT NOT NULL, parent TEXT NOT NULL,
    scope_start INTEGER NOT NULL, scope_end INTEGER NOT NULL, visible_from INTEGER NOT NULL,
    line INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ocaml_bindings_file ON ocaml_bindings(file);
"""

_SELF_NAMES = frozenset({"self", "this", "cls", "super", "static", "Self"})
# Methods the standard types of most languages have (strings, collections, streams, objects,
# futures). A call like `value.length()` or `entry.getKey()` is almost always one of those, even
# when the repository happens to define a single method of that name, so it is only linked when
# the object it is called on is named after the class (`currentWrite.length()`).
BUILTIN_MEMBERS = frozenset(
    {
        # strings
        "length", "charAt", "substring", "indexOf", "lastIndexOf", "startsWith", "endsWith",
        "startswith", "endswith", "toLowerCase", "toUpperCase", "lower", "upper", "strip",
        "lstrip", "rstrip", "trim", "trimStart", "trimEnd", "split", "rsplit", "splitlines",
        "join", "replace", "replaceAll", "format", "encode", "decode", "isEmpty", "isBlank",
        "matches", "repeat", "padStart", "padEnd", "concat", "chars", "toCharArray", "getBytes",
        "as_bytes", "as_str", "to_string", "to_owned", "equalsIgnoreCase", "compareTo",
        "contains", "includes", "capitalize", "casefold", "isdigit", "isalpha", "isspace",
        # objects and numbers
        "equals", "hashCode", "toString", "getClass", "clone", "valueOf", "intValue",
        "longValue", "doubleValue", "booleanValue", "toFixed", "toJSON", "getMessage",
        "getCause", "printStackTrace", "Error", "String",
        # collections and iterators
        "size", "append", "extend", "insert", "push", "shift", "unshift", "slice", "splice",
        "keys", "values", "items", "entries", "getKey", "getValue", "setValue", "containsKey",
        "containsValue", "keySet", "entrySet", "putAll", "addAll", "removeAll", "retainAll",
        "putIfAbsent", "getOrDefault", "computeIfAbsent", "toArray", "asList", "stream",
        "iterator", "hasNext", "next", "forEach", "filter", "reduce", "find", "findIndex",
        "some", "every", "sort", "sorted", "reverse", "count", "index", "update", "setdefault",
        "copy", "first", "last", "peek", "poll", "offer", "delete", "flat", "flatMap", "fill",
        "collect", "toList", "subList", "remove", "clear", "isPresent", "orElse", "ifPresent",
        "unwrap", "expect", "is_some", "is_none", "is_empty", "iter", "into_iter",
        # streams, files, futures, locks
        "read", "write", "close", "flush", "readline", "readlines", "writelines", "seek",
        "tell", "readLine", "print", "println", "printf", "then", "catch", "finally",
        "wait", "notify", "notifyAll", "sleep", "interrupt", "Lock", "Unlock", "RLock",
        "RUnlock", "Done", "Close", "Read", "Write", "Wait", "Load", "Store", "Reset",
        # Rust standard traits
        "as_ref", "as_mut", "borrow", "borrow_mut", "deref", "deref_mut", "default", "from_str",
        "to_vec", "push_str", "unwrap_or", "unwrap_or_else", "map_err", "and_then", "ok_or",
        "read_to_end", "read_to_string", "write_all", "write_str", "try_from", "try_into",
        "partial_cmp", "hash", "drop", "strip_prefix", "strip_suffix", "starts_with", "ends_with",
        "split_once", "to_lowercase", "to_uppercase", "open", "as_deref", "as_deref_mut",
        "as_path", "as_os_str", "to_path_buf", "to_str", "file_name", "file_stem", "extension",
        "is_file", "is_dir", "exists", "current_dir", "args", "arg", "envs", "spawn", "lines",
        "cloned", "copied", "enumerate", "zip", "chain", "rev", "nth", "position", "or_insert",
        "or_insert_with", "or_default", "get_mut", "as_slice", "into_inner",
    }
)  # fmt: skip
_DART_BUILTIN_MEMBERS = frozenset(
    {
        "cancel", "listen", "dispose", "addListener", "removeListener", "firstWhere",
        "complete", "whereType", "lastWhere", "singleWhere", "notifyListeners",
        "completeError", "toList", "toSet", "setState",
    }
)  # fmt: skip
_OBJC_BUILTIN_MEMBERS = frozenset(
    {
        "alloc", "init", "new", "copy", "mutableCopy", "description", "isEqual:", "count",
        "objectAtIndex:", "objectForKey:", "addObject:", "removeObject:", "containsObject:",
        "setObject:forKey:", "sharedApplication", "sharedSession", "defaultCenter",
        "dataTaskWithURL:completionHandler:", "addSubview:", "removeFromSuperview",
        "isKindOfClass:", "isMemberOfClass:", "respondsToSelector:", "conformsToProtocol:",
    }
)  # fmt: skip
# Go tests' `t`, `b` and `tb`: a call on one is the testing package's (`t.Cleanup()`).
_GO_TESTING_NAMES = frozenset({"t", "b", "tb"})
# The language's own global objects, used without an import: `JSON.parse()`, `Math.max()`,
# `System.exit()`. A call on one never reaches the repository's code.
_GLOBAL_OBJECTS = {
    "js": frozenset(
        {
            "JSON", "Math", "Object", "Array", "Promise", "Reflect", "Number", "String", "Date",
            "console", "Intl", "Symbol", "Buffer", "process", "window", "document", "globalThis",
            "navigator", "location", "localStorage", "sessionStorage", "performance", "Atomics",
            "BigInt", "Proxy", "RegExp", "Error", "URL", "URLSearchParams", "crypto",
        }
    ),
    "jvm": frozenset(
        {
            "System", "Math", "String", "Integer", "Long", "Double", "Float", "Boolean",
            "Character", "Byte", "Short", "Thread", "Runtime", "StrictMath", "Class",
        }
    ),
}  # fmt: skip
_TYPE_KINDS = frozenset({"class", "struct", "interface", "trait", "type", "enum"})
_LITERAL_STARTS = ('"', "'", "`", "[", "{")
# A Go method's receiver name and type: `func (db *DB) run(`, `func (l *List[T]) Len(`.
_GO_RECEIVER_RE = re.compile(r"func\s*\(\s*(\w+)\s+\*?\s*(\w+)")
# Languages where a bare call never reaches a method (it needs an object: Go's `len(x)` is not
# `func (h *Head) len()`). Java and C++ call their own class's methods bare.
_RECEIVER_FAMILIES = frozenset({"go", "python", "js", "rust"})
# Languages whose bare calls reach only their own module's names, imported names and (Go) their
# package's, and whose imports the parser records. Elsewhere (C, Rust, Java's inherited methods,
# Ruby, PHP) a name defined once in the repository is still followed.
_IMPORT_FAMILIES = frozenset({"go", "python", "js"})
_JS_EXTENSIONS = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".mts", ".cjs", ".cts")
# Callers scanned per name; a name referenced more often than this is too generic to follow.
_MAX_CALLER_REFS = 300


@dataclass(frozen=True)
class DefRow:
    file: str
    name: str
    parent: str
    kind: str
    start: int
    end: int
    chunk_id: str | None
    signature: str = ""

    @property
    def qualified_name(self) -> str:
        return f"{self.parent}.{self.name}" if self.parent else self.name


@dataclass(frozen=True)
class RefRow:
    file: str
    chunk_id: str | None
    name: str
    qualifier: str
    line: int
    offset: int = -1


@dataclass
class FileSymbols:
    """One file's facts, ready to store."""

    path: str
    language: str
    defs: list[DefRow] = field(default_factory=list)
    refs: list[RefRow] = field(default_factory=list)
    imports: list[tuple[str, str, str]] = field(default_factory=list)  # (name, module, original)
    opens: list[tuple[str, int, int]] = field(default_factory=list)  # OCaml: (module, start, end)
    ocaml_bindings: list[OcamlBinding] = field(default_factory=list)


def normalise(name: str) -> str:
    """Case- and underscore-insensitive form: ``select_context`` == ``selectContext``."""
    return name.replace("_", "").replace("-", "").lower()


class SymbolStore:
    """SQLite persistence of one repository's symbol facts."""

    def __init__(self, repo_id: str, data_dir: str | Path) -> None:
        self.db_path = symbols_db_path(data_dir, repo_id)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(_SCHEMA)
            if "offset" not in {row[1] for row in conn.execute("PRAGMA table_info(refs)")}:
                conn.execute("BEGIN IMMEDIATE")
                if "offset" not in {row[1] for row in conn.execute("PRAGMA table_info(refs)")}:
                    conn.execute("ALTER TABLE refs ADD COLUMN offset INTEGER NOT NULL DEFAULT -1")

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path)
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def reset(self) -> None:
        with self._connect() as conn:
            for table in ("defs", "refs", "imports", "opens", "ocaml_bindings"):
                conn.execute(f"DELETE FROM {table}")  # noqa: S608

    def delete_files(self, paths: Iterable[str]) -> None:
        rows = [(p,) for p in paths]
        with self._connect() as conn:
            for table in ("defs", "refs", "imports", "opens", "ocaml_bindings"):
                conn.executemany(f"DELETE FROM {table} WHERE file = ?", rows)  # noqa: S608

    def replace_files(self, files: list[FileSymbols]) -> None:
        """Store ``files``' facts, replacing whatever was stored for them before."""
        self.delete_files(f.path for f in files)
        with self._connect() as conn:
            conn.executemany(
                "INSERT INTO defs VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (d.file, d.name, d.parent, d.kind, d.start, d.end, d.chunk_id, d.signature)
                    for f in files
                    for d in f.defs
                ],
            )
            conn.executemany(
                "INSERT INTO refs VALUES (?, ?, ?, ?, ?, ?)",
                [
                    (r.file, r.chunk_id, r.name, r.qualifier, r.line, r.offset)
                    for f in files
                    for r in f.refs
                ],
            )
            conn.executemany(
                "INSERT INTO imports VALUES (?, ?, ?, ?)",
                [(f.path, *imp) for f in files for imp in f.imports],
            )
            conn.executemany(
                "INSERT INTO opens VALUES (?, ?, ?, ?)",
                [(f.path, *opened) for f in files for opened in f.opens],
            )
            conn.executemany(
                "INSERT INTO ocaml_bindings VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        f.path,
                        b.kind,
                        b.name,
                        b.parent,
                        b.scope_start,
                        b.scope_end,
                        b.visible_from,
                        b.line,
                    )
                    for f in files
                    for b in f.ocaml_bindings
                ],
            )

    def load(self) -> SymbolTable:
        with self._connect() as conn:
            defs = [DefRow(*row) for row in conn.execute("SELECT * FROM defs")]
            refs = [RefRow(*row) for row in conn.execute("SELECT * FROM refs")]
            imports = list(conn.execute("SELECT file, name, module, original FROM imports"))
            opens = list(conn.execute("SELECT * FROM opens"))
            bindings = list(conn.execute("SELECT * FROM ocaml_bindings"))
        return SymbolTable(defs, refs, imports, opens, bindings)


class SymbolTable:
    """In-memory symbol facts with call resolution."""

    def __init__(
        self,
        defs: list[DefRow],
        refs: list[RefRow],
        imports: Iterable[tuple[str, str, str, str]],
        opens: Iterable[tuple[str, str, int, int]] = (),
        bindings: Iterable[tuple[str, str, str, str, int, int, int, int]] = (),
    ) -> None:
        self.defs = defs
        self.refs = refs
        self.by_name: dict[str, list[DefRow]] = defaultdict(list)
        self.by_norm: dict[str, list[DefRow]] = defaultdict(list)
        self.by_chunk: dict[str, list[DefRow]] = defaultdict(list)
        self.by_file: dict[str, list[DefRow]] = defaultdict(list)
        self._dart_visible: dict[str, set[str]] = {}
        self._solidity_orders: dict[DefRow, list[DefRow]] = {}
        self._dart_libs: dict[str, list[str]] = defaultdict(list)
        for d in defs:
            if (
                d.name == "name"
                and not d.parent
                and posixpath.basename(d.file) == "pubspec.yaml"
                and d.signature.startswith("name: ")
            ):
                package = d.signature.removeprefix("name: ")
                self._dart_libs[package].append(posixpath.join(posixpath.dirname(d.file), "lib"))
            self.by_file[d.file].append(d)
            self.by_name[d.name].append(d)
            self.by_norm[normalise(d.name)].append(d)
            if d.file.endswith(".m") and ":" in d.name:
                self.by_norm[normalise(d.name.split(":", 1)[0])].append(d)
            if d.chunk_id:
                self.by_chunk[d.chunk_id].append(d)
        self.refs_by_chunk: dict[str, list[RefRow]] = defaultdict(list)
        self.refs_by_name: dict[str, list[RefRow]] = defaultdict(list)
        for r in refs:
            if r.chunk_id:
                self.refs_by_chunk[r.chunk_id].append(r)
            self.refs_by_name[r.name].append(r)
        self.imports: dict[str, dict[str, tuple[str, str]]] = defaultdict(dict)
        for file, name, module, original in imports:
            self.imports[file][name] = (module, original)
        self._opens: dict[str, list[tuple[str, int, int]]] = defaultdict(list)
        for file, module, start, end in opens:
            self._opens[file].append((module, start, end))
        self._ocaml_bindings: dict[str, list[OcamlBinding]] = defaultdict(list)
        for file, kind, name, parent, start, end, visible, line in bindings:
            self._ocaml_bindings[file].append(
                OcamlBinding(kind, name, parent, start, end, visible, line)
            )
        self._ocaml_exports: dict[tuple[str | None, ...], list[tuple[str, OcamlBinding]]] = (
            defaultdict(list)
        )
        self._ocaml_events_by_name: dict[tuple[str, str], list[OcamlBinding]] = defaultdict(list)
        self._ocaml_opens: dict[str, list[OcamlBinding]] = defaultdict(list)
        self._ocaml_event_defs: dict[tuple[str, OcamlBinding], DefRow] = {}
        self._ocaml_final: dict[tuple[str, str, str], OcamlBinding] = {}
        ocaml_defs: dict[tuple[str, str, str], list[DefRow]] = defaultdict(list)
        ocaml_local_defs: dict[tuple[str, str], list[DefRow]] = defaultdict(list)
        for d in defs:
            if d.kind == "function" and _language_family(d.file) == "ocaml":
                ocaml_defs[(d.file, d.parent, d.name)].append(d)
                ocaml_local_defs[(d.file, d.name)].append(d)
        for file, events in self._ocaml_bindings.items():
            for event in events:
                if event.kind == "open":
                    self._ocaml_opens[file].append(event)
                else:
                    self._ocaml_events_by_name[(file, event.name)].append(event)
                if event.kind == "function":
                    found = [
                        d
                        for d in ocaml_defs.get((file, event.parent, event.name), ())
                        if d.start <= event.line <= d.end
                    ]
                    if found:
                        self._ocaml_event_defs[(file, event)] = max(found, key=lambda d: d.start)
                elif event.kind == "local_function":
                    found = [
                        d
                        for d in ocaml_local_defs.get((file, event.name), ())
                        if d.parent.rpartition(".")[2] == event.parent.rpartition(".")[2]
                        and d.start <= event.line <= d.end
                    ]
                    if len(found) == 1:
                        self._ocaml_event_defs[(file, event)] = found[0]
        for file, events in self._ocaml_bindings.items():
            for event in events:
                if event.kind not in {"function", "value", "module", "alias"}:
                    continue
                parent, lower, upper = "", 0, float("inf")
                for part in event.parent.split(".") if event.parent else ():
                    module_events = sorted(
                        (
                            e
                            for e in self._ocaml_events_by_name.get((file, part), ())
                            if e.parent == parent
                            and e.kind in {"module", "alias"}
                            and lower <= e.scope_start
                            and e.scope_end <= upper
                        ),
                        key=lambda e: e.visible_from,
                    )
                    if not module_events or module_events[-1].kind == "alias":
                        break
                    lower = module_events[-2].visible_from if len(module_events) > 1 else lower
                    upper = module_events[-1].visible_from
                    parent = ".".join(filter(None, (parent, part)))
                if parent != event.parent or not (
                    lower <= event.scope_start and event.scope_end <= upper
                ):
                    continue
                key = (file, event.parent, event.name)
                if (
                    key not in self._ocaml_final
                    or self._ocaml_final[key].visible_from < event.visible_from
                ):
                    self._ocaml_final[key] = event
                folder, *modules = _ocaml_path(file, event.parent)
                library = normalise(posixpath.basename(folder))
                self._ocaml_exports[(folder, *modules, event.name)].append((file, event))
                self._ocaml_exports[(None, library, *modules, event.name)].append((file, event))
        for events in (*self._ocaml_events_by_name.values(), *self._ocaml_opens.values()):
            events.sort(key=lambda e: (e.scope_start, e.visible_from), reverse=True)
        self.files = {d.file for d in defs} | {r.file for r in refs} | set(self.imports)
        self._dirs: dict[str, list[str]] = defaultdict(list)
        for f in self.files:
            self._dirs[posixpath.dirname(f)].append(f)
        # Every directory name and file stem: the packages an import can name.
        self._package_names: set[str] = set()
        for f in self.files:
            *folders, name = f.split("/")
            self._package_names.update(folders)
            self._package_names.add(posixpath.splitext(name)[0])
        self._module_cache: dict[tuple[str, str], list[str]] = {}
        self._imported_cache: dict[tuple[str, str, str], set[str] | None] = {}
        self._go_module_roots: list[str] | None = None
        self._file_edges: Counter[tuple[str, str]] | None = None
        self._refs_by_file: dict[str, list[RefRow]] | None = None
        self._type_names = {d.name for d in defs if d.kind in _TYPE_KINDS}
        self._go_reach: dict[tuple[str, str], bool] = {}
        # OCaml functions by folder, modules and name; and, for `Lib.Foo.run`, by the name of the
        # folder (after a None, which no folder is called).
        self._ocaml_functions: dict[tuple[str | None, ...], list[DefRow]] = defaultdict(list)
        for d in defs:
            if d.kind == "function" and _language_family(d.file) == "ocaml":
                folder, *modules = _ocaml_path(d.file, d.parent)
                library = normalise(posixpath.basename(folder))
                self._ocaml_functions[(folder, *modules, d.name)].append(d)
                self._ocaml_functions[(None, library, *modules, d.name)].append(d)

    # --- lookups --------------------------------------------------------------------------------

    def lookup(self, identifier: str) -> list[DefRow]:
        """Definitions named ``identifier`` (or ``Container.name``), case/underscore-insensitive."""
        container, _, name = identifier.rpartition(".")
        found = self.by_norm.get(normalise(name), [])
        if container:
            wanted = normalise(container.rsplit(".", 1)[-1])
            other = [d for d in found if _language_family(d.file) != "ocaml"]
            scoped = [d for d in other if normalise(d.parent.rsplit(".", 1)[-1]) == wanted]
            parts = [normalise(p) for p in container.split(".")]
            ocaml: list[DefRow] = []
            suffix: list[DefRow] = []
            for d in found:
                if _language_family(d.file) != "ocaml":
                    continue
                folder, *modules = _ocaml_path(d.file, d.parent)
                path = [normalise(p) for p in folder.split("/") if p] + modules
                exact = len(parts) <= len(path) and path[-len(parts) :] == parts
                prefixed = len(parts) > len(modules) and parts[-len(modules) :] == modules
                if not exact and not prefixed:
                    continue
                if d.file in self._ocaml_bindings and d.kind == "function":
                    event = self._ocaml_final.get((d.file, d.parent, d.name))
                    if event is None or self._ocaml_binding_definition(d.file, event) != d:
                        continue
                (ocaml if exact else suffix).append(d)
            return [*scoped, *(ocaml or suffix)] or other
        return found

    def defs_in(self, file: str) -> list[DefRow]:
        """Every definition in ``file``, in source order."""
        return self.by_file.get(file, [])

    def enclosing(self, file: str, line: int) -> DefRow | None:
        """The innermost definition in ``file`` whose lines hold ``line``."""
        around = [d for d in self.by_file.get(file, []) if d.start <= line <= d.end]
        return min(around, key=lambda d: (d.end - d.start, -d.start), default=None)

    def call_sites(self, target: DefRow) -> list[tuple[RefRow, DefRow | None]]:
        """Where ``target`` is called: each call (its file and line) that resolves to it, with
        the definition the call sits in. Calls inside ``target`` itself are left out."""
        refs = self.refs_by_name.get(target.name, [])
        if len(refs) > _MAX_CALLER_REFS:
            return []
        key = (target.file, target.start)
        sites = []
        for ref in refs:
            if ref.file == target.file and target.start <= ref.line <= target.end:
                continue
            found = self.resolve(ref)
            if found is not None and (found.file, found.start) == key:
                sites.append((ref, self.enclosing(ref.file, ref.line)))
        return sites

    def calls_in(self, source: DefRow) -> list[tuple[RefRow, DefRow]]:
        """What ``source`` calls: the first call of each definition it resolves to, in line
        order. Calls to ``source`` itself are left out."""
        if self._refs_by_file is None:
            self._refs_by_file = defaultdict(list)
            for r in sorted(self.refs, key=lambda r: r.line):
                self._refs_by_file[r.file].append(r)
        seen = {(source.file, source.start)}
        calls = []
        for ref in self._refs_by_file.get(source.file, []):
            if not source.start <= ref.line <= source.end:
                continue
            found = self.resolve(ref)
            if found is not None and (found.file, found.start) not in seen:
                seen.add((found.file, found.start))
                calls.append((ref, found))
        return calls

    def callees(self, chunk_id: str, limit: int = 6) -> list[str]:
        """Chunks defining what ``chunk_id`` calls, most-called first."""
        own = set(self._chunk_defs(chunk_id))
        counts: Counter[str] = Counter()
        for ref in self.refs_by_chunk.get(chunk_id, ()):
            target = self.resolve(ref)
            if target is not None and target.chunk_id and target.chunk_id != chunk_id:
                if (target.file, target.start) not in own:
                    counts[target.chunk_id] += 1
        return [cid for cid, _ in counts.most_common(limit)]

    def callers(self, chunk_id: str, limit: int = 6) -> list[str]:
        """Chunks that call something defined in ``chunk_id``."""
        own = self.by_chunk.get(chunk_id, [])
        own_keys = {(d.file, d.start) for d in own}
        counts: Counter[str] = Counter()
        for name in {d.name for d in own}:
            refs = self.refs_by_name.get(name, [])
            if len(refs) > _MAX_CALLER_REFS:
                continue
            for ref in refs:
                if not ref.chunk_id or ref.chunk_id == chunk_id:
                    continue
                target = self.resolve(ref)
                if target is not None and (target.file, target.start) in own_keys:
                    counts[ref.chunk_id] += 1
        return [cid for cid, _ in counts.most_common(limit)]

    def _own_method(
        self, ref: RefRow, candidates: list[DefRow], family: str | None
    ) -> DefRow | None:
        """The method ``ref`` calls on the receiver of the method it sits in: `self.run()` in a
        class, Go's `db.Compact()` inside `func (db *DB) run()`. Found by the type the two
        methods share, so a name many types define (`Compact`, `get`) still resolves."""
        bare = ref.qualifier in _SELF_NAMES and ref.qualifier != "super"
        if not bare and not (family == "go" and ref.qualifier.isidentifier()):
            return None
        around = [
            d
            for d in self.by_file.get(ref.file, ())
            if d.kind == "method" and d.start <= ref.line <= d.end
        ]
        if not around:
            return None
        method = max(around, key=lambda d: d.start)
        if not method.parent:
            return None
        if not bare:
            match = _GO_RECEIVER_RE.match(method.signature)
            if match is None or match.group(1) != ref.qualifier:
                return None  # `c.Compact()` on some other object
        folder = posixpath.dirname(ref.file)
        found = [
            d
            for d in candidates
            if d.parent == method.parent
            and (d.file == ref.file or (family == "go" and posixpath.dirname(d.file) == folder))
        ]
        return found[0] if len(found) == 1 else None

    def _chunk_defs(self, chunk_id: str) -> list[tuple[str, int]]:
        return [(d.file, d.start) for d in self.by_chunk.get(chunk_id, ())]

    # --- resolution -----------------------------------------------------------------------------

    def resolve(self, ref: RefRow) -> DefRow | None:
        """The definition a call site refers to, or ``None`` when it can't be told apart."""
        target = self._resolve(ref)
        if target is not None and _language_family(target.file) is None:
            if _language_family(ref.file) is not None:
                return None  # code never calls a config key or a docs heading
        return target

    def _resolve(self, ref: RefRow) -> DefRow | None:
        if _language_family(ref.file) == "ocaml":
            return self._ocaml_resolve(ref)
        if _language_family(ref.file) == "solidity":
            return self._solidity_resolve(ref)
        family = _language_family(ref.file)
        candidates = _same_language(self.by_name.get(ref.name, []), ref.file)
        if family == "dart" and len(candidates) > 1:
            candidates = prefer_dart_classes(candidates)
        if family == "objc" and ref.qualifier:
            candidates = [d for d in candidates if _language_family(d.file) != "c"]
        candidates = first_overloads(candidates)
        if not candidates:
            return None
        root = ref.qualifier.split(".", 1)[0].split("(", 1)[0] if ref.qualifier else ""
        own = self._own_method(ref, candidates, family)
        if own is not None:
            return own
        if ref.qualifier in _SELF_NAMES:  # `self.run()`; not `self.items.append()`
            same = [d for d in candidates if d.file == ref.file]
            return same[0] if len(same) == 1 else None
        imported = self.imports.get(ref.file, {})
        if ref.qualifier:
            if root in imported:
                files = self.imported_files(*imported[root], ref.file)
                if files is None:
                    return None  # `time.Duration`, `Arrays.asList`: another project's code
                found = [d for d in candidates if d.file in files]
                if len(found) == 1:
                    return found[0]
                if family == "dart":
                    return None
            if root in _GLOBAL_OBJECTS.get(family or "", ()) and root not in self._type_names:
                return None
            # An object named after its type: `gson.fromJson()` on a Gson, `db.head.Compact()`
            # on a Head, when exactly one type fits (not `flask.url_for()`: a module).
            if len(candidates) > 1 and root not in imported:
                typed = [d for d in candidates if d.parent and _object_of_type(ref.qualifier, d)]
                if len(typed) == 1 and _language_family(typed[0].file) is not None:
                    return typed[0]
            # A method called on some object: only follow a name defined exactly once, never
            # from a literal (`"1".repeat(3)`), and a standard-type method name only when the
            # object is named after the class.
            if (
                len(candidates) != 1
                or len(ref.name) < 4
                or ref.qualifier.startswith(_LITERAL_STARTS)
                or ref.qualifier[:1].isdigit()
            ):
                return None
            target = candidates[0]
            if family == "objc" and root[:1].isupper() and not _object_of_type(root, target):
                return None  # A class message must reach a method on that class.
            builtin = ref.name in BUILTIN_MEMBERS or (
                family == "objc" and ref.name in _OBJC_BUILTIN_MEMBERS
            )
            if family == "dart" and ref.name in _DART_BUILTIN_MEMBERS:
                builtin = True
            if builtin and not _named_after(ref.qualifier, target.parent):
                return None
            if family == "go" and root not in imported:
                if target.kind != "method" or not self._go_reaches(ref.file, target.file):
                    return None  # `w.Flush()` on another package's type
                if root in _GO_TESTING_NAMES and ref.file.endswith("_test.go"):
                    return None  # `t.Cleanup()` is testing's
            return target
        receiver = family in _RECEIVER_FAMILIES
        if receiver:
            candidates = [d for d in candidates if d.kind != "method"]
        same_file = [d for d in candidates if d.file == ref.file]
        if len(same_file) == 1:
            return same_file[0]
        if len(same_file) > 1:
            top = [d for d in same_file if not d.parent]
            return top[0] if len(top) == 1 else None
        if family == "dart" and imported:
            if ref.file not in self._dart_visible:
                self._dart_visible[ref.file] = {
                    file
                    for name, (uri, _) in imported.items()
                    if name == uri or not name or name == f"part {uri}"
                    for file in self.imported_files(uri, "", ref.file) or ()
                }
            visible = self._dart_visible[ref.file]
            found = [d for d in candidates if d.file in visible]
            return found[0] if len(found) == 1 else None
        if ref.name in imported:
            module, original = imported[ref.name]
            files = self.imported_files(module, original, ref.file)
            if files is None:
                return None  # `from click import echo`: not this repository's `echo`
            wanted = original if original and original != "default" else ref.name
            named = [
                d
                for d in _same_language(self.by_name.get(wanted, candidates), ref.file)
                if not (receiver and d.kind == "method")
            ]
            found = [d for d in named if d.file in files]
            if not found:  # re-exported: `from .app import Flask` in `flask/__init__.py`
                for file in files:
                    if wanted in self.imports.get(file, {}):
                        again = self.imported_files(*self.imports[file][wanted], file) or set()
                        found += [d for d in named if d.file in again]
            if found:
                return found[0]
            if files and len(named) == 1:
                return named[0]  # this repository's module says so, and only one is defined
        if family == "python":  # pytest fixtures: a conftest.py in this folder or above
            shared = [
                d
                for d in candidates
                if posixpath.basename(d.file) == "conftest.py"
                and ref.file.startswith(posixpath.dirname(d.file) + "/" if "/" in d.file else "")
            ]
            return shared[0] if len(shared) == 1 else None
        if family == "js":
            return None  # other modules' code is named through imports
        same_dir = [
            d for d in candidates if posixpath.dirname(d.file) == posixpath.dirname(ref.file)
        ]
        if len(same_dir) == 1:
            return same_dir[0]  # Go and C: same package / same directory
        if family == "go":
            return None  # other packages only as `pkg.Name`
        return candidates[0] if len(candidates) == 1 else None

    def _solidity_resolve(self, ref: RefRow) -> DefRow | None:
        """What `f()`, `super.f()` or `IERC20.f()` (a call on a variable of that type) reaches: a
        member of that contract or the ones it inherits from, or, for `f()`, a top-level name."""
        name = ref.qualifier
        if not name or name in _SELF_NAMES:
            around = self.enclosing(ref.file, ref.line)
            name = around.qualified_name.split(".")[0] if around else ""
        contract = self._solidity_top_level(name, ref.file)
        order = self._solidity_order(contract) if contract else []
        for c in order[1:] if ref.qualifier == "super" else order:
            for d in self.by_name.get(ref.name, ()):
                if d.file == c.file and d.parent == c.name:
                    return d
        return None if ref.qualifier else self._solidity_top_level(ref.name, ref.file)

    def _solidity_order(self, contract: DefRow) -> list[DefRow]:
        """``contract`` and those it inherits from, in the order Solidity searches them: its C3
        linearization, where the last base comes first and a shared parent after all its heirs."""
        if contract in self._solidity_orders:
            return self._solidity_orders[contract]
        order = self._solidity_orders[contract] = [contract]  # set first: broken code can loop
        names = re.sub(r"\([^)]*\)", "", contract.signature.partition(" is ")[2]).split(",")
        found = [
            self._solidity_top_level(n.rpartition(".")[2].strip(), contract.file) for n in names
        ]
        bases = [b for b in reversed(found) if b]
        rows = [*(self._solidity_order(b) for b in bases), bases]
        while rows := [row for row in rows if row]:
            heads = [row[0] for row in rows]
            first = next((h for h in heads if not any(h in r[1:] for r in rows)), heads[0])
            order.append(first)
            rows = [[d for d in row if d != first] for row in rows]
        return order

    def _solidity_top_level(self, name: str, file: str) -> DefRow | None:
        """The contract or other top-level ``name`` seen from ``file``: its own, or the only one."""
        found = [d for d in self.by_name.get(name, ()) if not d.parent and d.file.endswith(".sol")]
        found = [d for d in found if d.file == file] or found
        return found[0] if len({d.file for d in found}) == 1 else None

    def _ocaml_resolve(self, ref: RefRow) -> DefRow | None:
        """What `run x`, `Foo.run x` or `obj#run` reaches. A function is looked for in the modules
        around the call, from the inside out, then in those open there, last one first. A file is
        a module, in one named after its folder."""
        if (
            ref.offset >= 0
            and ref.file in self._ocaml_bindings
            and (not ref.qualifier or ref.qualifier[0].isupper())
        ):
            return self._ocaml_ordered_resolve(ref)
        around = self.enclosing(ref.file, ref.line)
        inside = around.qualified_name if around else ""
        if ref.qualifier and not ref.qualifier[0].isupper():  # an object: only a method, if its
            found = [  # class is the one around the call or is named like the object
                d
                for d in self.by_name.get(ref.name, [])
                if d.kind == "method"
                and _language_family(d.file) == "ocaml"
                and (
                    d.file == ref.file and inside.startswith(f"{d.parent}.")
                    if ref.qualifier == "self"
                    else normalise(d.parent.rpartition(".")[2]) == normalise(ref.qualifier)
                )
            ]
            return found[0] if len(found) == 1 else None
        here = _ocaml_path(ref.file, inside)
        opens = reversed(self._opens.get(ref.file, []))
        opened = ["", *(module for module, start, end in opens if start <= ref.line <= end)]
        for module in opened:
            path = [normalise(m) for m in f"{module}.{ref.qualifier}".split(".") if m]
            places: list[list[str | None]] = [[*here[:n]] for n in range(len(here), 0, -1)]
            places.append([None])
            for place in places:
                functions = self._ocaml_functions.get((*place, *path, ref.name))
                if functions:
                    functions = first_overloads(functions)
                    return functions[0] if len(functions) == 1 else None
        return None

    def _ocaml_binding_definition(self, file: str, event: OcamlBinding) -> DefRow | None:
        return self._ocaml_event_defs.get((file, event))

    def _ocaml_ordered_resolve(self, ref: RefRow) -> DefRow | None:
        name = ref.qualifier.split(".")[0] if ref.qualifier else ref.name
        candidates = self._ocaml_events_by_name.get((ref.file, name), [])
        opens = self._ocaml_opens.get(ref.file, ())
        events = [
            e
            for e in heapq.merge(
                candidates, opens, key=lambda e: (e.scope_start, e.visible_from), reverse=True
            )
            if e.scope_start <= ref.offset < e.scope_end and e.visible_from <= ref.offset
        ]
        around = self.enclosing(ref.file, ref.line)
        inside = around.qualified_name if around else ""
        here = _ocaml_path(ref.file, inside)

        def exported(path: str, member: str = ref.name) -> tuple[bool, DefRow | None]:
            parts = [normalise(p) for p in path.split(".") if p]
            places: list[list[str | None]] = [[*here[:n]] for n in range(len(here), 0, -1)]
            places.append([None])
            for place in places:
                found = self._ocaml_exports.get((*place, *parts, member), [])
                legacy = [
                    d
                    for d in self._ocaml_functions.get((*place, *parts, member), [])
                    if d.file not in self._ocaml_bindings and d.file != ref.file
                ]
                if not found and not legacy:
                    continue
                files = {f for f, _ in found if f != ref.file} | {d.file for d in legacy}
                if not files:
                    continue
                if len(files) != 1:
                    return True, None
                file = next(iter(files))
                if legacy:
                    definitions = first_overloads(legacy)
                    return True, definitions[0] if len(definitions) == 1 else None
                event = max((e for f, e in found if f == file), key=lambda e: e.visible_from)
                return True, self._ocaml_binding_definition(file, event)
            return False, None

        def local_module(
            path: str, position: int, member: str = ref.name, *, missing_is_absent: bool = False
        ) -> tuple[bool, DefRow | None, bool]:
            """Return member presence, its definition, and whether a local structure is known."""
            root = path.split(".")[0]
            modules = [
                e
                for e in self._ocaml_events_by_name.get((ref.file, root), ())
                if e.kind in {"module", "alias", "local_module", "local_alias"}
                and e.scope_start <= position < e.scope_end
                and (
                    e.visible_from <= position
                    or any(
                        r.kind == "recursive_module"
                        and r.line == e.line
                        and r.scope_end == e.visible_from
                        and r.scope_start <= position < r.scope_end
                        for r in self._ocaml_events_by_name.get((ref.file, root), ())
                    )
                )
            ]
            if not modules:
                return False, None, False
            event = modules[0]
            if event.kind in {"alias", "local_alias"}:
                found, target = exported(path, member)
                return found or not missing_is_absent, target, False
            parts = (*path.split(".")[1:], member)
            for i, part in enumerate(parts):
                bodies = [
                    e
                    for e in self._ocaml_events_by_name.get((ref.file, event.name), ())
                    if e.kind == "module_body"
                    and e.parent == event.parent
                    and e.visible_from == event.visible_from
                ]
                if len(bodies) != 1:
                    return True, None, True
                body = bodies[0]
                parent = ".".join(filter(None, (event.parent, event.name)))
                matches = [
                    e
                    for e in self._ocaml_events_by_name.get((ref.file, part), ())
                    if e.parent == parent
                    and e.kind
                    in {
                        "function",
                        "local_function",
                        "value",
                        "local_value",
                        "module",
                        "alias",
                        "local_module",
                        "local_alias",
                    }
                    and e.scope_start == body.scope_start
                    and e.scope_end == body.scope_end
                ]
                if not matches:
                    return not missing_is_absent, None, True
                event = max(matches, key=lambda e: e.visible_from)
                if i < len(parts) - 1 and event.kind not in {"module", "local_module"}:
                    return True, None, True
            return True, self._ocaml_binding_definition(ref.file, event), True

        for event in events:
            if ref.qualifier and event.kind in {
                "module",
                "alias",
                "local_module",
                "local_alias",
                "recursive_module",
            }:
                return local_module(ref.qualifier, ref.offset)[1]
            if (
                not ref.qualifier
                and event.kind in {"function", "local_function", "value", "local_value"}
                and event.name == ref.name
            ):
                return self._ocaml_binding_definition(ref.file, event)
            if event.kind == "open":
                found, target, known_local = local_module(
                    event.name, event.visible_from, name, missing_is_absent=True
                )
                if not found and not known_local:
                    found, target = exported(event.name, name)
                if not found and not known_local and ref.qualifier:
                    found, target = exported(f"{event.name}.{ref.qualifier}")
                    if found:
                        return target
                if found:
                    if not ref.qualifier:
                        return target
                    path = f"{event.name}.{ref.qualifier}"
                    local, target, _ = local_module(path, event.visible_from)
                    return target if local else exported(path)[1]
        return exported(ref.qualifier)[1] if ref.qualifier else None

    def _go_reaches(self, from_file: str, def_file: str) -> bool:
        """Whether Go code in ``from_file`` can call a method defined in ``def_file`` on some
        value: the same package, or a package its package imports (a variable declared in
        another of its files carries that file's imports). True as well when one of those
        imports is this repository's but can't be placed, since it might be that one."""
        here, there = posixpath.dirname(from_file), posixpath.dirname(def_file)
        if here == there:
            return True
        key = (here, there)
        if key not in self._go_reach:
            self._go_reach[key] = any(
                files is not None and (not files or def_file in files)
                for file in self._dirs.get(here, [])
                for module, original in self.imports.get(file, {}).values()
                for files in (self.imported_files(module, original, file),)
            )
        return self._go_reach[key]

    def imported_files(self, module: str, original: str, from_file: str) -> set[str] | None:
        """Files a name imported in ``from_file`` comes from.

        A class or submodule has its own file (Java's ``com.google.gson.Gson``, Python's
        ``from flask import json``); else the name is in its module's files. Empty when the
        import is the repository's but can't be placed, ``None`` when it is another project's:
        the standard library or a dependency.
        """
        key = (
            module,
            original,
            from_file if module.startswith(".") or _language_family(from_file) == "dart" else "",
        )
        if key in self._imported_cache:
            return self._imported_cache[key]
        found: set[str] | None = None
        if not self._outside(module, from_file):
            own: list[str] = []
            if original and original != "default" and "/" not in module:
                submodule = module + original if module.endswith(".") else f"{module}.{original}"
                own = self.module_files(submodule, from_file)
            found = set(own or self.module_files(module, from_file))
            if _language_family(from_file) == "dart":
                # Follow exports and library parts, never private imports.
                pending = list(found)
                while pending:
                    file = pending.pop()
                    for name, (uri, _) in self.imports.get(file, {}).items():
                        if name not in (f"export {uri}", f"part {uri}"):
                            continue
                        for target in self.module_files(uri, file):
                            if target not in found:
                                found.add(target)
                                pending.append(target)
        self._imported_cache[key] = found
        return found

    def _outside(self, module: str, from_file: str) -> bool:
        """Whether an import names another project's code: a Python, Java or JS/TS package the
        repository doesn't contain, or a Go path outside the repository's own modules."""
        family = _language_family(from_file)
        if family == "dart":
            if module.startswith("dart:"):
                return True
            if module.startswith("package:"):
                return not self.module_files(module, from_file)
            return False
        if module.startswith(".") or family not in {"go", "python", "jvm", "js"}:
            return False
        if family == "go":
            roots = self._go_roots()
            if roots:
                return not any((module + "/").startswith(root) for root in roots)
            return "." not in module.split("/", 1)[0]  # the standard library: `fmt`, `net/http`
        if family == "jvm":  # the package's folder; `common.TestTypes` is a class in `common`
            parts = module.split(".")
            while len(parts) > 1 and parts[-1][:1].isupper():
                parts.pop()
            package = "/".join(parts)
            return not any(d == package or d.endswith("/" + package) for d in self._dirs)
        if family == "js":
            parts = module.split("/")
            name = parts[1] if module.startswith("@") and len(parts) > 1 else parts[0]
        else:
            name = module.split(".", 1)[0]
        return name not in self._package_names

    def _go_roots(self) -> list[str]:
        """This repository's Go module paths, learned from its imports: the prefix that most
        import paths share before a directory of the repository (`github.com/org/repo/`)."""
        if self._go_module_roots is None:
            votes: dict[str, set[str]] = defaultdict(set)
            for file, bound in self.imports.items():
                if _language_family(file) != "go":
                    continue
                for module, _ in bound.values():
                    segments = module.split("/")
                    for size in range(len(segments) - 1, 0, -1):
                        suffix = "/".join(segments[-size:])
                        if suffix in self._dirs:
                            votes["/".join(segments[:-size]) + "/"].add(suffix)
                            break
            best = max((len(dirs) for dirs in votes.values()), default=0)
            self._go_module_roots = [
                root for root, dirs in votes.items() if len(dirs) >= max(2, best // 5)
            ]
        return self._go_module_roots

    def module_files(self, module: str, from_file: str) -> list[str]:
        """Files in this repository that an import of ``module`` from ``from_file`` refers to."""
        key = (
            module,
            from_file if module.startswith(".") or _language_family(from_file) == "dart" else "",
        )
        if key in self._module_cache:
            return self._module_cache[key]
        files = self._module_files(module, from_file)
        self._module_cache[key] = files
        return files

    def _module_files(self, module: str, from_file: str) -> list[str]:
        if not module:
            return []
        base_dir = posixpath.dirname(from_file)
        if _language_family(from_file) == "dart":
            if module.startswith("dart:"):
                return []
            if module.startswith("package:"):
                package, _, rest = module.removeprefix("package:").partition("/")
                if not package or not rest:
                    return []
                if ".." in rest.split("/") or rest.startswith("/"):
                    return []
                return [
                    f"{lib}/{rest}"
                    for lib in self._dart_libs.get(package, ())
                    if f"{lib}/{rest}" in self.files
                ]
            target = posixpath.normpath(posixpath.join(base_dir, module))
            return [target] if target in self.files else []
        if module.startswith(("./", "../")):  # JS/TS relative import
            target = posixpath.normpath(posixpath.join(base_dir, module))
            stem = target
            for ext in (".js", ".jsx", ".mjs", ".cjs"):
                if stem.endswith(ext):
                    stem = stem[: -len(ext)]  # TS imports name the compiled .js file
            candidates = [target] + [stem + e for e in _JS_EXTENSIONS]
            candidates += [f"{stem}/index{e}" for e in _JS_EXTENSIONS]
            return [c for c in candidates if c in self.files][:1]
        if module.startswith("."):  # Python relative import
            level = len(module) - len(module.lstrip("."))
            parts = module.lstrip(".").split(".") if module.lstrip(".") else []
            anchor = base_dir
            for _ in range(level - 1):
                anchor = posixpath.dirname(anchor)
            path = posixpath.join(anchor, *parts) if parts else anchor
            return [c for c in (f"{path}.py", f"{path}/__init__.py") if c in self.files]
        if "/" in module:  # Go package path: files in the directory with the longest suffix match
            for root in self._go_roots():  # exact when it names one of the repository's modules
                folder = module.removeprefix(root) if module.startswith(root) else None
                if module + "/" == root:
                    folder = ""  # the module's root package
                if folder is not None and folder in self._dirs:
                    return list(self._dirs[folder])
            segments = module.split("/")
            for size in range(len(segments), 0, -1):
                suffix = "/".join(segments[-size:])
                dirs = [d for d in self._dirs if d == suffix or d.endswith("/" + suffix)]
                if len(dirs) == 1:
                    return list(self._dirs[dirs[0]])
            return []
        dotted = module.replace(".", "/")
        endings = (f"{dotted}.py", f"{dotted}/__init__.py", f"{dotted}.java", f"{dotted}.kt")
        return [f for f in self.files if f.endswith(endings) and _segment_match(f, dotted)]

    # --- file graph -----------------------------------------------------------------------------

    def file_edges(self) -> Counter[tuple[str, str]]:
        """How often each file uses another: resolved calls plus resolved imports."""
        if self._file_edges is None:
            self._file_edges = self._count_file_edges()
        return Counter(self._file_edges)

    def _count_file_edges(self) -> Counter[tuple[str, str]]:
        edges: Counter[tuple[str, str]] = Counter()
        for ref in self.refs:
            target = self.resolve(ref)
            if target is not None and target.file != ref.file:
                edges[(ref.file, target.file)] += 1
        for file, bound in self.imports.items():
            for module, original in bound.values():
                for target_file in self.imported_files(module, original, file) or ():
                    if target_file != file:
                        edges[(file, target_file)] += 1
        return edges

    def incoming(self) -> Counter[tuple[str, int]]:
        """How many places in other files use each definition: resolved calls and, for a type,
        lines that call it, its methods (`head.Appender()`) or through it
        (`SearcherBuilder::new()`, `TypeToken.get(...)`)."""
        counts: Counter[tuple[str, int]] = Counter()
        type_lines: dict[tuple[str, int], set[tuple[str, int]]] = defaultdict(set)
        for ref in self.refs:
            target = self.resolve(ref)
            if target is not None and target.file != ref.file:
                counts[(target.file, target.start)] += 1
                if target.parent:
                    owner = self._type_named(target.parent.rsplit(".", 1)[-1], target.file)
                    if owner is not None and owner.file != ref.file:
                        type_lines[(owner.file, owner.start)].add((ref.file, ref.line))
                if target.kind in _TYPE_KINDS:
                    type_lines[(target.file, target.start)].add((ref.file, ref.line))
            if ref.qualifier and ref.qualifier[:1].isupper():
                owner = self._type_named(ref.qualifier.split(".", 1)[0].split("(", 1)[0], ref.file)
                if owner is not None and owner.file != ref.file:
                    type_lines[(owner.file, owner.start)].add((ref.file, ref.line))
        for key, lines in type_lines.items():
            counts[key] = len(lines)  # one per line: `new Builder().add()` uses Builder once
        return counts

    def _type_named(self, name: str, from_file: str) -> DefRow | None:
        types = [
            d
            for d in _same_language(self.by_name.get(name, []), from_file)
            if d.kind in _TYPE_KINDS
        ]
        return types[0] if len(types) == 1 else None


def _segment_match(path: str, dotted: str) -> bool:
    """``dotted`` must match whole path segments (``a/b`` matches ``src/a/b.py``, not ``xa/b.py``)."""
    index = path.rfind(dotted)
    return index == 0 or path[index - 1] == "/"


# Languages whose code can call each other's definitions. Any other language is a family of its
# own. A call in one family never resolves to a definition in another (`text.replace(...)` in
# TypeScript is not a Python function that happens to be called `replace`).
_SHARED_FAMILIES = {
    **dict.fromkeys(("javascript", "typescript"), "js"),
    **dict.fromkeys(("c", "cpp"), "c"),
    **dict.fromkeys(("java", "kotlin"), "jvm"),
    "bash": "shell",
}
_LANGUAGE_FAMILIES = {
    **{ext: _SHARED_FAMILIES.get(lang, lang) for ext, lang in EXTENSION_LANGUAGES.items()},
    **dict.fromkeys((".pyx", ".ipynb"), "python"),
    ".scala": "jvm",
}


def _named_after(qualifier: str, parent: str) -> bool:
    """Whether the object in ``qualifier`` is named after the class ``parent``: `currentWrite`,
    `new CurrentWrite()` or `self.currentWrite` for `CurrentWrite`; `map` for `LinkedTreeMap`."""
    owner = parent.rsplit(".", 1)[-1].lower()
    if not owner:
        return False
    # Qualifiers are stored without spaces: `new CurrentWrite()` is `newCurrentWrite()`.
    words = {
        re.sub(r"^new(?=[A-Z])", "", word).lower()
        for word in re.findall(r"[A-Za-z_][A-Za-z0-9_]*", qualifier)
        if word not in _SELF_NAMES
    }
    camel = re.findall(r"[A-Z]?[a-z0-9]+|[A-Z]+(?![a-z])", parent.rsplit(".", 1)[-1])
    tail = camel[-1].lower() if camel else ""
    return any(owner in word or (len(word) >= 3 and word == tail) for word in words)


_OBJECT_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _object_of_type(qualifier: str, d: DefRow) -> bool:
    """Whether the object a method is called on (the last name in ``qualifier``) is named
    exactly after the type that defines ``d``: `gson` for Gson, `db.head` for Head,
    `jsonWriter` for JsonWriter, `GlobSetBuilder::new`. A shared last word is not enough
    (`listener` is not a pipeListener), and calls on a call's result (`get().run()`) and
    one-letter names never are."""
    *path, last = qualifier.split(".")
    if not _OBJECT_NAME_RE.fullmatch(last) or last in _SELF_NAMES:
        return False
    word = last.strip("_").lower()
    if len(word) < 2 or word != d.parent.rsplit(".", 1)[-1].lower():
        return False
    if path and last[:1].isupper():
        # A type reached through a path: `JsonReader.JsonStringBuilder` must be that nested
        # type, and `searcher::Encoding` must live in a `searcher` module (`io::Error` is the
        # standard library's, not this repository's `Error`).
        before = path[-1]
        if before[:1].isupper():
            return d.parent.endswith(f"{before}.{last}")
        segments = {posixpath.splitext(part)[0] for part in d.file.split("/")}
        return before in segments
    return True


def _ocaml_path(file: str, inside: str) -> list[str]:
    """Where OCaml code is: its folder, the module its file is, and the modules inside that."""
    folder, name = posixpath.split(posixpath.splitext(file)[0])
    return [folder, normalise(name), *(normalise(m) for m in inside.split(".") if m)]


def _language_family(path: str) -> str | None:
    return _LANGUAGE_FAMILIES.get(posixpath.splitext(path)[1].lower())


def prefer_dart_classes(defs: list[DefRow]) -> list[DefRow]:
    """Foo() names the class when both Foo and its unnamed constructor are indexed."""
    classes = {(d.file, d.name) for d in defs if d.kind == "class" and d.file.endswith(".dart")}
    return [
        d
        for d in defs
        if not (d.kind == "constructor" and d.parent == d.name and (d.file, d.name) in classes)
    ]


def first_overloads(defs: list[DefRow]) -> list[DefRow]:
    """``defs`` with overloads counted once: a name defined several times on one type of one
    file (Java's `toJson(Object)` and `toJson(Object, Type)`, a Python property's getter and
    setter) is one definition, normally the first. Objective-C method implementations take
    precedence over declarations. A call reaches one overload, and which one is a type question
    the symbol table can't answer."""
    first: dict[tuple[str, str, str, str], DefRow] = {}
    for d in defs:
        key = (d.file, d.parent, d.name, d.kind)
        existing = first.get(key)
        objc_implementation = (
            existing is not None
            and d.file.endswith(".m")
            and (
                (existing.signature.endswith(";") and not d.signature.endswith(";"))
                or (
                    existing.signature.startswith("@interface")
                    and d.signature.startswith("@implementation")
                )
            )
        )
        if existing is None or objc_implementation or d.start < existing.start:
            first[key] = d
    return list(first.values()) if len(first) < len(defs) else defs


def overloads_of(defs: list[DefRow], d: DefRow) -> list[DefRow]:
    """Every overload of ``d`` among ``defs`` (``d`` itself included), in source order."""
    return sorted(
        (
            o
            for o in defs
            if (o.file, o.parent, o.name, o.kind) == (d.file, d.parent, d.name, d.kind)
        ),
        key=lambda o: o.start,
    )


def _same_language(candidates: list[DefRow], from_file: str) -> list[DefRow]:
    """The candidates a call in ``from_file`` can reach: same language family (or not code).

    Definitions that aren't code (a key in a JSON fixture, a docs heading) are kept so that they
    still count when deciding whether a name is defined only once: a name that is also a config
    key is too common to follow on an unknown object. :meth:`SymbolTable.resolve` never returns
    them."""
    family = _language_family(from_file)
    if family is None:
        return candidates
    families = {family, None}
    if family == "objc":
        families.add("c")  # Objective-C is a superset of C and can call C functions.
    return [d for d in candidates if _language_family(d.file) in families]
