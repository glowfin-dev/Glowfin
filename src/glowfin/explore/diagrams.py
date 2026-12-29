"""Living diagrams: what calls what, and which files depend on which, from the symbol table.

Nothing here calls an LLM, so a diagram costs no tokens and is always current with the index.

* :func:`call_flow` draws one definition with the code that calls it and the code it calls
  (two levels down by default). Calls are followed with the same resolution the search uses:
  through the file's imports first, and a name defined in several places (``get``, ``run``) is
  left out rather than guessed.
* :func:`module_map` draws the repository's most central files (the repo map's PageRank order)
  and how often each one calls into or imports another.

Both render as Mermaid (for docs and pull requests) and as plain nodes and edges (for the web
app, which lays them out itself and opens the code behind a node when it is clicked).
"""

from __future__ import annotations

import posixpath
import re
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from typing import Any

from glowfin.retrieval.router import in_test_module, is_test_path
from glowfin.storage.symbols import (
    DefRow,
    RefRow,
    SymbolTable,
    first_overloads,
    overloads_of,
    prefer_dart_classes,
)

# Definitions that aren't code: Markdown sections, config keys, build targets, notebook cells.
NON_CODE_KINDS = frozenset(
    {"section", "config", "target", "stage", "cell", "markdown cell", "module"}
)
# Call sites scanned for the callers of one name; beyond this the name is too generic to follow.
_MAX_CALLER_REFS = 3000
_LOCATION_RE = re.compile(r"^(?P<file>[^:]+):(?P<line>\d+)$")

# Node colours: the app's palette (focus purple, callers blue, the rest neutral).
_STYLES = {
    "focus": "fill:#2b2150,stroke:#7B61FF,stroke-width:2px,color:#e6edf3",
    "caller": "fill:#10233f,stroke:#4C7DFF,color:#e6edf3",
    "callee": "fill:#161b22,stroke:#3d444d,color:#e6edf3",
    "module": "fill:#161b22,stroke:#3d444d,color:#e6edf3",
}


class DiagramError(LookupError):
    """The diagram can't be drawn as asked; the message says why (it is shown to the user)."""


class AmbiguousTargetError(DiagramError):
    """A name matches definitions in several places."""

    def __init__(self, target: str, candidates: list[DefRow]) -> None:
        super().__init__(
            f"{target!r} is defined in {len(candidates)} places. Name one as FILE:LINE "
            "or Parent.name."
        )
        self.candidates = candidates


@dataclass(frozen=True)
class Node:
    id: str
    name: str
    kind: str
    file: str
    start: int
    end: int
    # "focus", "caller" or "callee" in a call flow; "module" in a module map.
    role: str


@dataclass(frozen=True)
class Edge:
    source: str
    target: str
    # Call sites (call flow) or calls plus imports (module map) behind the arrow.
    count: int = 1


@dataclass
class Diagram:
    kind: str  # "calls" or "modules"
    title: str
    nodes: list[Node]
    edges: list[Edge]
    notes: list[str] = field(default_factory=list)
    truncated: bool = False

    def node(self, node_id: str) -> Node:
        return next(n for n in self.nodes if n.id == node_id)

    def to_mermaid(self, link: Callable[[Node], str | None] | None = None) -> str:
        """The diagram as a Mermaid flowchart; ``link`` makes nodes clickable (to permalinks)."""
        lines = ["flowchart LR"]
        if self.kind == "modules":
            folders: dict[str, list[Node]] = defaultdict(list)
            for n in self.nodes:
                folders[posixpath.dirname(n.file)].append(n)
            for i, (folder, members) in enumerate(sorted(folders.items())):
                if not folder:
                    lines += [f"  {_mermaid_node(n, self.kind)}" for n in members]
                    continue
                lines.append(f'  subgraph g{i}["{_escape(folder + "/")}"]')
                lines += [f"    {_mermaid_node(n, self.kind)}" for n in members]
                lines.append("  end")
        else:
            lines += [f"  {_mermaid_node(n, self.kind)}" for n in self.nodes]
        heavy = _heavy_threshold(self.edges) if self.kind == "modules" else None
        for e in self.edges:
            if self.kind == "calls":
                arrow = f"-->|{e.count}|" if e.count > 1 else "-->"
            else:
                arrow = "==>" if heavy is not None and e.count >= heavy else "-->"
            lines.append(f"  {e.source} {arrow} {e.target}")
        for role, style in _STYLES.items():
            styled = [n.id for n in self.nodes if n.role == role]
            if styled:
                lines.append(f"  classDef {role} {style}")
                lines.append(f"  class {','.join(styled)} {role}")
        if link is not None:
            for n in self.nodes:
                url = link(n)
                if url:
                    where = f"{n.file}:{n.start}"
                    lines.append(f'  click {n.id} href "{_escape(url)}" "{_escape(where)}" _blank')
        return "\n".join(lines) + "\n"

    def to_dict(self, link: Callable[[Node], str | None] | None = None) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "title": self.title,
            "nodes": [asdict(n) for n in self.nodes],
            "edges": [asdict(e) for e in self.edges],
            "notes": self.notes,
            "truncated": self.truncated,
            "mermaid": self.to_mermaid(link),
        }


# --- finding the definition to draw --------------------------------------------------------------


def find_definition(table: SymbolTable, target: str) -> DefRow:
    """The definition ``target`` names: ``FILE:LINE`` (the innermost one there) or a name.

    A name may be qualified (``Store.get``, ``GlobSet::new``, ``Gson#toJson``). Exact names win
    over case/underscore-insensitive matches, and code over tests; overloads count as one
    definition (the first); a name still defined in several places raises
    :class:`AmbiguousTargetError` listing them.
    """
    target = target.strip().strip("`").removesuffix("()")
    location = _LOCATION_RE.match(target)
    if location:
        file = posixpath.normpath(location.group("file").removeprefix("./"))
        line = int(location.group("line"))
        if file not in table.files:
            raise DiagramError(f"{file} isn't in the index (index the repository again?).")
        enclosing = [d for d in table.defs_in(file) if d.start <= line <= d.end and _is_code(d)]
        if not enclosing:
            raise DiagramError(f"No function, class or method is defined at {file}:{line}.")
        return min(enclosing, key=lambda d: d.end - d.start)
    target = target.replace("::", ".").replace("#", ".").replace("->", ".")
    found = [d for d in table.lookup(target) if _is_code(d)]
    if not found:
        raise DiagramError(f"No function, class or method named {target!r} in the index.")
    exact = [d for d in found if target in (d.name, d.qualified_name)] or found
    preferred = [d for d in exact if not is_test_path(d.file)] or exact
    if "." not in target:
        preferred = prefer_dart_classes(preferred)
    unique = first_overloads(list({(d.file, d.start): d for d in preferred}.values()))
    if len(unique) == 1:
        return unique[0]
    raise AmbiguousTargetError(target, sorted(unique, key=lambda d: (d.file, d.start)))


# --- call flow -----------------------------------------------------------------------------------


class CallIndex:
    """Call sites grouped by file, and who encloses a line."""

    def __init__(self, table: SymbolTable) -> None:
        self.table = table
        self.refs_by_file: dict[str, list[RefRow]] = defaultdict(list)
        for ref in table.refs:
            self.refs_by_file[ref.file].append(ref)
        self.ambiguous: Counter[str] = Counter()

    def enclosing(self, file: str, line: int) -> DefRow | None:
        around = [d for d in self.table.defs_in(file) if d.start <= line <= d.end and _is_code(d)]
        return min(around, key=lambda d: d.end - d.start) if around else None

    def overloads(self, unit: DefRow) -> list[DefRow]:
        """``unit`` and its overloads, which are drawn as one definition (the first)."""
        return overloads_of(self.table.defs_in(unit.file), unit) or [unit]

    def callees(self, unit: DefRow, *, overloads: bool = True) -> Counter[DefRow]:
        """What ``unit`` (with its overloads, unless ``overloads`` is false) calls outside
        itself, with how many call sites."""
        bodies = self.overloads(unit) if overloads else [unit]
        counts: Counter[DefRow] = Counter()
        for ref in self.refs_by_file.get(unit.file, ()):
            if not any(body.start <= ref.line <= body.end for body in bodies):
                continue
            target = self.table.resolve(ref)
            if target is None:
                if len(first_overloads(self.table.by_name.get(ref.name, []))) > 1:
                    self.ambiguous[ref.name] += 1
                continue
            if not _is_code(target) or any(_inside(target, body) for body in bodies):
                continue
            counts[target] += 1
        return counts

    def callers(
        self, unit: DefRow
    ) -> tuple[Counter[tuple[str, int]], dict[tuple[str, int], Node], int]:
        """Who calls ``unit`` (or one of its overloads): call-site counts per caller, the caller
        nodes, and test callers."""
        counts: Counter[tuple[str, int]] = Counter()
        found: dict[tuple[str, int], Node] = {}
        tests = 0
        bodies = self.overloads(unit)
        first = (bodies[0].file, bodies[0].start)
        refs = self.table.refs_by_name.get(unit.name, [])
        if len(refs) > _MAX_CALLER_REFS:
            return counts, found, tests
        for ref in refs:
            if ref.file == unit.file and any(b.start <= ref.line <= b.end for b in bodies):
                continue  # recursion, or one overload calling another
            target = self.table.resolve(ref)
            if target is None or (target.file, target.start) != first:
                continue
            caller = self.enclosing(ref.file, ref.line)
            if is_test_path(ref.file) or (caller and in_test_module(caller.qualified_name)):
                tests += 1
                continue
            if caller is not None:
                key = (caller.file, caller.start)
                found.setdefault(key, _def_node("", caller, "caller"))
            else:  # top-level code (a script, a module body)
                key = (ref.file, 0)
                found.setdefault(
                    key,
                    Node(
                        "",
                        posixpath.basename(ref.file),
                        "file",
                        ref.file,
                        ref.line,
                        ref.line,
                        "caller",
                    ),
                )
            counts[key] += 1
        return counts, found, tests


def call_flow(
    table: SymbolTable,
    focus: DefRow,
    *,
    depth: int = 2,
    fan_out: int = 6,
    max_nodes: int = 32,
) -> Diagram:
    """``focus``, the code that calls it (one level up) and the code it calls (``depth`` down).

    Each definition shows at most ``fan_out`` callers or callees (the most-called first; half as
    many below the first level), and the diagram at most ``max_nodes`` nodes.
    """
    calls = CallIndex(table)
    nodes: dict[tuple[str, int], Node] = {}
    edges: Counter[tuple[str, str]] = Counter()
    notes: list[str] = []
    truncated = False
    overloads = calls.overloads(focus)
    focus = overloads[0]
    if len(overloads) > 1:
        notes.append(
            f"{focus.qualified_name} has {len(overloads)} overloads; they are drawn as one."
        )

    def add(key: tuple[str, int], node: Node) -> Node:
        if key not in nodes:
            nodes[key] = replace(node, id=f"n{len(nodes)}")
        return nodes[key]

    root = add((focus.file, focus.start), _def_node("", focus, "focus"))

    counts, callers, tests = calls.callers(focus)
    ranked = sorted(counts.items(), key=lambda kv: (-kv[1], callers[kv[0]].name))
    for key, count in ranked[:fan_out]:
        edges[(add(key, callers[key]).id, root.id)] += count
    if len(ranked) > fan_out:
        truncated = True
        notes.append(f"Showing the {fan_out} busiest of {len(ranked)} callers.")
    if tests:
        notes.append(f"Called from {tests} place{'s' * (tests != 1)} in tests (not shown).")
    if not ranked and not tests:
        notes.append("Nothing in the index calls it (it may be an entry point or called by name).")

    frontier = [focus]
    visited = {(focus.file, focus.start)}
    for level in range(depth):
        limit = fan_out if level == 0 else max(2, fan_out // 2)
        following: list[DefRow] = []
        for unit in frontier:
            source = nodes[(unit.file, unit.start)].id
            ranked_callees = sorted(
                calls.callees(unit).items(), key=lambda kv: (-kv[1], kv[0].qualified_name)
            )
            for i, (target, count) in enumerate(ranked_callees):
                key = (target.file, target.start)
                if i >= limit or (key not in nodes and len(nodes) >= max_nodes):
                    truncated = True
                    break
                node = add(key, _def_node("", target, "callee"))
                edges[(source, node.id)] += count
                if key not in visited:
                    visited.add(key)
                    following.append(target)
        frontier = following
    if truncated and not any(n.startswith("Showing") for n in notes):
        notes.append("Only the most-called code is shown at each step.")
    if calls.ambiguous:
        names = ", ".join(f"`{n}`" for n, _ in calls.ambiguous.most_common(3))
        notes.append(
            f"Calls to names defined in several places ({names}) are left out rather than guessed."
        )
    return Diagram(
        kind="calls",
        title=f"Call flow of {focus.qualified_name}",
        nodes=list(nodes.values()),
        edges=[Edge(s, t, c) for (s, t), c in edges.items()],
        notes=notes,
        truncated=truncated,
    )


# --- module map ----------------------------------------------------------------------------------


def module_map(
    table: SymbolTable,
    ranked_files: list[str],
    *,
    prefix: str = "",
    limit: int = 18,
    max_edges: int = 40,
) -> Diagram:
    """The ``limit`` most central code files (under ``prefix``) and how they depend on each other.

    ``ranked_files`` is the repo map's order (most central first); files it doesn't list follow
    in path order.
    """
    prefix = prefix.strip().strip("/")
    code_files = {d.file for d in table.defs if _is_code(d)}
    ordered = list(dict.fromkeys([*ranked_files, *sorted(code_files)]))
    candidates = [
        f
        for f in ordered
        if f in code_files and not is_test_path(f) and (not prefix or f.startswith(prefix + "/"))
    ]
    if not candidates:
        where = f" under {prefix}/" if prefix else ""
        raise DiagramError(f"No indexed code files{where}.")
    chosen = candidates[:limit]
    ids = {path: f"n{i}" for i, path in enumerate(chosen)}
    between: Counter[tuple[str, str]] = Counter()
    for (source, target), count in table.file_edges().items():
        if source in ids and target in ids:
            between[(ids[source], ids[target])] += count
    shown = between.most_common(max_edges)
    notes: list[str] = []
    where = f" under {prefix}/" if prefix else ""
    if len(candidates) > limit:
        notes.append(f"The {limit} most central of {len(candidates)} code files{where}.")
    if len(between) > max_edges:
        notes.append(f"Showing the {max_edges} strongest of {len(between)} dependencies.")
    nodes = [
        Node(ids[path], posixpath.basename(path), "file", path, 1, 1, "module") for path in chosen
    ]
    return Diagram(
        kind="modules",
        title=f"Module map{' of ' + prefix + '/' if prefix else ''}",
        nodes=nodes,
        edges=[Edge(s, t, c) for (s, t), c in sorted(shown, key=lambda e: (e[0][0], e[0][1]))],
        notes=notes,
        truncated=len(candidates) > limit or len(between) > max_edges,
    )


# --- helpers -------------------------------------------------------------------------------------


def _is_code(d: DefRow) -> bool:
    return d.kind not in NON_CODE_KINDS


def _inside(d: DefRow, unit: DefRow) -> bool:
    return d.file == unit.file and unit.start <= d.start and d.end <= unit.end


def _def_node(node_id: str, d: DefRow, role: str) -> Node:
    return Node(node_id, d.qualified_name, d.kind, d.file, d.start, d.end, role)


def _heavy_threshold(edges: list[Edge]) -> int | None:
    """The count from which a module edge is drawn thick: the top quarter, when there are a few."""
    if len(edges) < 4:
        return None
    counts = sorted((e.count for e in edges), reverse=True)
    return max(2, counts[len(counts) // 4])


def _escape(text: str) -> str:
    return (
        text.replace('"', "#quot;").replace("<", "#lt;").replace(">", "#gt;").replace("`", "#96;")
    )


def _short(path: str, width: int = 38) -> str:
    if len(path) <= width:
        return path
    parts = path.split("/")
    return "…/" + "/".join(parts[-2:])


def _mermaid_node(node: Node, kind: str) -> str:
    if kind == "modules":
        label = _escape(node.name)
    else:
        label = f"{_escape(node.name)}<br/>{_escape(_short(node.file))}:{node.start}"
    return f'{node.id}["{label}"]'
