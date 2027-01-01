"""Drift detection, cheapest checks first.

:func:`detect_drift` reads the documentation as statements and runs three checks, each only on
what the previous ones left open:

1. **References** (no tokens): names, flags, commands, environment variables and paths the docs
   mention that no longer exist (:mod:`glowfin.drift.references`).
2. **Values** (no tokens): documented defaults that differ from the literal the code assigns
   (:mod:`glowfin.drift.values`), or, when the code sets none, from the default another page gives
   (:mod:`glowfin.drift.contradictions`).
3. **Claims** (LLM): concrete statements the first two couldn't settle, judged in batches against
   the code most related to them and the definitions of the names they mention, with every
   "incorrect" verdict confirmed and every verdict cached (:mod:`glowfin.drift.judge`). Each run
   asks about statements no earlier run settled, and keeps earlier verdicts while the code they
   were judged on is unchanged (:mod:`glowfin.drift.memo`), so repeated runs cover them all.

Without an LLM (``glowfin drift --no-llm``, or no key in CI) the first two still run.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from glowfin.drift.agents import agent_glob_findings
from glowfin.drift.contradictions import Contradiction, find_contradictions
from glowfin.drift.docset import (
    CHECKED_ROLES,
    CURRENT_ROLES,
    DocFile,
    DocRole,
    DocRules,
    Tree,
    classify,
    is_doc_path,
)
from glowfin.drift.evidence import (
    COMMON_ANCHOR_HITS,
    NON_CODE_KINDS,
    anchors_of,
    definitions_for,
    doc_folders,
    focus,
    is_product_code,
    lines_around,
    listed_values,
    quoted,
    rank_anchor_hits,
    rare_anchors,
    setting_anchors,
    words_of,
)
from glowfin.drift.findings import DriftFinding, fingerprint
from glowfin.drift.fixes import attach_fixes
from glowfin.drift.history import History
from glowfin.drift.judge import Item, StatementJudge
from glowfin.drift.links import BrokenLink, check_links
from glowfin.drift.memo import Remembered, StatementMemo
from glowfin.drift.project import Project
from glowfin.drift.references import check_references
from glowfin.drift.selection import CodeNames, choose
from glowfin.drift.statements import Statement, read_statements
from glowfin.drift.values import (
    ValueIndex,
    ValueVerdict,
    check_values,
    served_port_claims,
    value_claims,
)
from glowfin.generation.prompt import ContextExcerpt, select_context
from glowfin.generation.redact import redact_excerpts
from glowfin.languages import CODE_SUFFIXES, any_suffix
from glowfin.retrieval.router import is_test_path
from glowfin.utils.files import OutsideRepoError, repo_file
from glowfin.utils.lines import split_lines
from glowfin.utils.logger import get_logger

if TYPE_CHECKING:
    from glowfin.generation.llm.base import BaseLLMClient
    from glowfin.ingestion.chunker import IndexChunk
    from glowfin.storage.metadata import RepoRecord
    from glowfin.utils.cache import DiskCache

logger = get_logger("drift.runner")

# Docs about process rather than behaviour: checked for stale references, not sent to the LLM.
# Guidelines for contributors ("Always include `metav1.TypeMeta`") are rules for new code, not
# statements about the code there is.
_PROCESS_DOCS = (
    "contributing",
    "security",
    "code_of_conduct",
    "code-of-conduct",
    "support",
    "governance",
    "coding_guidelines",
    "coding-guidelines",
    "style_guide",
    "style-guide",
    "styleguide",
)
_PROCESS_FOLDERS = frozenset(
    {"community", "contributing", "contribution_guidelines", "contributors", "governance"}
)
_DIGIT_RE = re.compile(r"\d")
_LINK_RE = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
_WORD_RE = re.compile(r"[A-Za-z]{2,}")
# Fenced blocks that show an example document rather than state facts about this project.
_EXAMPLE_BLOCKS = frozenset({"markdown", "md"})
_EVIDENCE_TOKENS = 900
_EVIDENCE_CHUNKS = 3
_EVIDENCE_LINES = 40  # the most lines of one chunk shown, around what the statement names
_ANCHOR_CHUNKS = 2  # chunks holding the statement's exact text
_LISTING_CHUNKS = 1  # code holding most of the values it lists, as strings
_SETTING_CHUNKS = 1  # code filling in a setting a statement about defaults names
_CALLER_LINES = 16  # lines shown around each call of cited code
# A name assigned in cited lines (`const changed = ...`, `x := ...`, `let x = ...`, `x = ...`).
_ASSIGNED_RE = re.compile(
    r"^\s*(?:(?:const|let|var|val|auto|my|final)\s+(?:mut\s+)?)?([A-Za-z_]\w{3,})\s*"
    r"(?::\s*[\w<>\[\], .]+?)?\s*:?=(?![=>])"
)
_USE_SEARCH_LINES = 80  # how far below the cited lines a use is looked for
_USE_CONTEXT = 4  # lines shown on each side of it
_DEFINITION_CHUNKS = 2  # definitions of the names it mentions
DEFAULT_MAX_LLM_STATEMENTS = 60

ProgressCallback = Callable[[str, int, int], None]


@dataclass
class DriftRun:
    findings: list[DriftFinding]
    statements: int = 0
    llm_statements: int = 0
    llm_calls: int = 0
    doc_files: list[str] = field(default_factory=list)
    llm_error: Exception | None = None  # the LLM stopped answering partway (rate limit, outage)
    llm_skipped: int = 0  # statements left unchecked without a usable verdict
    llm_remembered: int = 0  # verdicts kept from earlier runs (the code they cite is unchanged)
    skipped_docs: dict[str, int] = field(default_factory=dict)  # role -> documents not checked
    notes: list[str] = field(default_factory=list)  # limits of this run (e.g. a shallow clone)


@dataclass
class Workspace:
    """What every check of one run shares: the files, their history and what the project owns."""

    root: Path
    history: History
    tree: Tree
    project: Project
    roles: dict[str, DocRole] = field(default_factory=dict)

    @classmethod
    def open(cls, root: str | Path, *, exclude: Iterable[str | Path] = ()) -> Workspace:
        root = Path(root).expanduser().resolve()
        history = History(root, exclude=exclude)
        tree = Tree.of(history.files_now())
        return cls(root, history, tree, Project.read(root, tree))

    def exists(self, name: str, is_path: bool = False) -> bool:
        """Whether a repository path, or a name in the code (not the docs), exists now."""
        if is_path:
            return name.rstrip("/") in self.tree.files or name.rstrip("/") in self.tree.dirs
        return bool(self.history.present_now([name]))


def documentation(
    workspace: Workspace, ignore_file: str = ".glowfinignore"
) -> tuple[list[tuple[DocFile, str]], dict[str, int]]:
    """The repository's documentation with its roles: the files to check, and how many of each
    other role were left out."""
    from glowfin.utils.ignore import IgnoreFilter

    root = workspace.root
    ignore = IgnoreFilter.for_repo(root, ignore_file)
    rules = DocRules.load(root)
    checked: list[tuple[DocFile, str]] = []
    skipped: dict[str, int] = {}
    for rel in sorted(workspace.tree.files):
        if not is_doc_path(rel) or ignore.is_ignored(rel):
            continue
        try:
            path = repo_file(root, rel)
            # A link to a file git ignores (a local `.env`) is no documentation either.
            if path.relative_to(root).as_posix() not in workspace.tree.files:
                raise OutsideRepoError("it links to a file that isn't part of the repository")
            text = path.read_text(encoding="utf-8", errors="replace")
        except OutsideRepoError as exc:
            logger.warning("Not checking %s: %s", rel, exc)
            continue
        except OSError:
            continue
        doc = classify(rel, workspace.tree, text[:3000], rules)
        workspace.roles[rel] = doc.role
        if doc.role in CHECKED_ROLES:
            checked.append((doc, text))
        else:
            skipped[doc.role.value] = skipped.get(doc.role.value, 0) + 1
    return checked, skipped


async def detect_drift(
    state: Any,
    repo: RepoRecord,
    *,
    llm: BaseLLMClient | None = None,
    cache: DiskCache | None = None,
    only_files: set[str] | None = None,
    max_llm_statements: int = DEFAULT_MAX_LLM_STATEMENTS,
    redact: bool = True,
    progress: ProgressCallback | None = None,
    on_findings: Callable[[DriftRun], None] | None = None,
    exclude: Iterable[str | Path] = (),
) -> DriftRun:
    """Check ``repo``'s documentation against its code (see the module docstring).

    ``on_findings`` gets the run so far once the zero-token checks are done, before the
    LLM's (so a reader sees the certain findings while the slow part runs)."""
    root = Path(repo.source)
    workspace = await asyncio.to_thread(Workspace.open, root, exclude=exclude)
    docs, skipped = await asyncio.to_thread(
        documentation, workspace, state.config.index.ignore_file
    )
    docs = [(d, text) for d, text in docs if only_files is None or d.path in only_files]
    statements = [s for doc, text in docs for s in read_statements(doc.path, text)]

    def finish(run: DriftRun) -> DriftRun:
        run.doc_files = [d.path for d, _ in docs]
        run.skipped_docs = skipped
        return run

    run = await check_statements(
        state,
        repo,
        statements,
        docs=[(d.path, text) for d, text in docs],
        llm=llm,
        cache=cache,
        max_llm_statements=max_llm_statements,
        redact=redact,
        progress=progress,
        workspace=workspace,
        on_findings=(lambda partial: on_findings(finish(partial))) if on_findings else None,
    )
    return finish(run)


def _link_finding(
    broken: BrokenLink, workspace: Workspace, roles: dict[str, DocRole]
) -> DriftFinding:
    link, commit = broken.link, broken.commit
    return DriftFinding(
        claim=link.text,
        doc_file=link.doc_file,
        doc_line=link.line,
        status="stale",
        score=1.0,
        reason=broken.reason,
        kind="reference",
        suggestion=broken.suggestion,
        subject=link.target,
        confidence=broken.confidence,
        evidence={
            "mention": "link" if broken.kind == "file" else "anchor",
            "target": link.path,
            "anchor": link.anchor or None,
            "moved_to": broken.moved_to,
            "heading": broken.heading or None,
            "new_heading": broken.new_heading or None,
            "commit": commit.sha if commit else None,
            "date": commit.date if commit else None,
            "subject": commit.subject if commit else None,
            "published": bool(commit and workspace.history.published(commit.sha)),
        },
        doc_role=roles.get(link.doc_file, DocRole.CURRENT).value,
    )


def _value_reason(verdict: ValueVerdict, shown: str) -> str:
    claim, code = verdict.claim, verdict.evidence.value
    if claim.form == "url":  # "`tool serve` ... http://localhost:8000"
        if verdict.supported:
            return f"`{claim.command}` listens on port `{code}` unless given `--port`."
        return (
            f"The docs show `{claim.command}` at port `{claim.value}`; without `--port` it "
            f"listens on `{code}`."
        )
    if verdict.supported:
        return f"`{shown}` defaults to `{code}` in the code."
    if code == "<missing>":
        return f"The docs say `{shown}` defaults to `{claim.value}`; not in values.yaml."
    return f"The docs say `{shown}` defaults to `{claim.value}`; the code sets `{code}`."


def _contradiction_finding(pair: Contradiction, roles: dict[str, DocRole]) -> DriftFinding:
    s, there = pair.claim.statement, pair.other.statement
    return DriftFinding(
        claim=s.text,
        doc_file=s.doc_file,
        doc_line=s.line,
        status="contradicted",
        score=1.0,
        reason=(
            f"This page says `{pair.claim.key}` defaults to `{pair.claim.value}`; "
            f"`{there.doc_file}:{there.line}` says `{pair.other.value}`."
        ),
        kind="value",
        subject=pair.claim.key,
        # Nothing says which page is right, so a CI gate doesn't fail on it by default.
        confidence="medium",
        evidence={
            "documented": pair.claim.value,
            "target": there.doc_file,  # so a change to either page counts (--changed-since)
            "target_line": there.line,
            "target_claim": there.text,
            "target_value": pair.other.value,
        },
        doc_role=roles.get(s.doc_file, DocRole.CURRENT).value,
        # Not the ID of the same line's value check: dismissing one must not hide the other.
        fingerprint=fingerprint(s.doc_file, "page", s.text, pair.claim.key),
    )


async def check_statements(
    state: Any,
    repo: RepoRecord,
    statements: list[Statement],
    *,
    llm: BaseLLMClient | None = None,
    cache: DiskCache | None = None,
    max_llm_statements: int = DEFAULT_MAX_LLM_STATEMENTS,
    redact: bool = True,
    progress: ProgressCallback | None = None,
    llm_filter: Callable[[Statement], bool] | None = None,
    workspace: Workspace | None = None,
    on_findings: Callable[[DriftRun], None] | None = None,
    docs: list[tuple[str, str]] | None = None,
) -> DriftRun:
    """Run the checks on ``statements`` (from docs, or a single statement to fact-check), and
    on the links of ``docs`` (path, text) when given."""
    report = progress or (lambda _stage, _done, _total: None)
    root = Path(repo.source)
    report("references", 0, len(statements))
    if workspace is None:
        workspace = await asyncio.to_thread(Workspace.open, root)
    roles = workspace.roles

    findings: list[DriftFinding] = []
    decided: set[tuple[str, int]] = set()
    references = await asyncio.to_thread(
        check_references, statements, workspace.project, workspace.history, workspace.tree, roles
    )
    for ref in references:
        decided.add((ref.statement.doc_file, ref.statement.line))
        findings.append(
            DriftFinding(
                claim=ref.statement.text,
                doc_file=ref.statement.doc_file,
                doc_line=ref.statement.line,
                status="stale",
                score=1.0,
                reason=ref.reason,
                kind="reference",
                suggestion=ref.suggestion,
                subject=ref.name,
                confidence=ref.confidence,
                evidence={**ref.evidence.to_dict(), "mention": ref.kind},
                doc_role=roles.get(ref.statement.doc_file, DocRole.CURRENT).value,
            )
        )
    notes: list[str] = []
    if workspace.history.untrusted:
        notes.append(workspace.history.untrusted)
    elif not workspace.history.is_git:
        notes.append(
            "Not a git checkout: without history, names the docs mention can't be shown to have "
            "been removed, so none are reported."
        )
    elif workspace.history.shallow:
        notes.append(
            "Shallow clone: only the fetched history was searched for removed names. Fetch the "
            "full history (in GitHub Actions: `fetch-depth: 0`) to find older drift."
        )
    report("values", len(findings), len(statements))
    current = [s for s in statements if roles.get(s.doc_file, DocRole.CURRENT) in CURRENT_ROLES]
    claims = value_claims(current) + served_port_claims(current, workspace.project)
    # Any two checked pages can contradict each other, a contributing guide's included.
    documented = value_claims(statements)
    index = await asyncio.to_thread(ValueIndex.build, root, workspace.tree, claims + documented)
    for verdict in check_values(claims, index):
        s = verdict.claim.statement
        decided.add((s.doc_file, s.line))
        evidence = verdict.evidence
        shown = f"--{verdict.claim.key}" if verdict.claim.flag else verdict.claim.key
        findings.append(
            DriftFinding(
                claim=s.text,
                doc_file=s.doc_file,
                doc_line=s.line,
                status="supported" if verdict.supported else "contradicted",
                score=1.0,
                code_file=evidence.file,
                code_start=evidence.line,
                code_end=evidence.line,
                code_symbol=evidence.owner or None,
                code_excerpt=evidence.text,
                reason=_value_reason(verdict, shown),
                kind="value",
                suggestion=(
                    None if verdict.supported or evidence.value == "<missing>" else evidence.value
                ),
                subject=verdict.claim.key,
                confidence=verdict.confidence,  # type: ignore[arg-type]
                evidence={
                    "binding": evidence.kind,
                    "sites": verdict.sites,
                    "documented": verdict.claim.value,
                },
                doc_role=roles.get(s.doc_file, DocRole.CURRENT).value,
            )
        )
    pairs = await asyncio.to_thread(find_contradictions, documented, index, root, workspace.tree)
    for pair in pairs:
        for side in (pair.claim.statement, pair.other.statement):
            decided.add((side.doc_file, side.line))
        findings.append(_contradiction_finding(pair, roles))

    if docs:
        report("links", len(findings), len(statements))
        broken = await asyncio.to_thread(check_links, docs, workspace.tree, workspace.history, root)
        findings += [_link_finding(b, workspace, roles) for b in broken]
        findings += agent_glob_findings(docs, workspace.tree, roles)

    await asyncio.to_thread(attach_fixes, findings, root, workspace.exists)

    symbols: Any = None
    run = DriftRun(findings, statements=len(statements), notes=notes)
    if llm is None:
        return run
    if on_findings is not None:
        on_findings(DriftRun(list(findings), statements=len(statements), notes=list(notes)))
    wanted = llm_filter or needs_llm
    candidates = [s for s in current if (s.doc_file, s.line) not in decided and wanted(s)]
    symbols = state.symbol_table(repo.id)
    memo: StatementMemo | None = None
    if llm_filter is None:  # documentation: every statement the code can settle, best first
        candidates = choose(candidates, CodeNames(symbols), len(candidates))
        memo = StatementMemo(cache, llm.model, root) if cache is not None else None
    else:  # statements the user asked about
        candidates = candidates[:max_llm_statements]
    checked: list[tuple[Statement, Remembered]] = []
    unknown: list[Statement] = []
    for statement in candidates:
        known = memo.recall(statement) if memo is not None else None
        if known is not None:
            checked.append((statement, known))
        else:
            unknown.append(statement)
    run.llm_remembered = len(checked)
    # The LLM budget goes to statements no earlier run settled, best first; one whose verdict on
    # this very evidence is cached costs nothing, so it doesn't count.

    async def around(file: str, start: int, end: int) -> list[ContextExcerpt]:
        found = await _callers_of(state, repo, symbols, file, start, end)
        found += await asyncio.to_thread(_uses_after, root, file, start, end)
        return redact_excerpts(found)[0] if redact else found

    judge = StatementJudge(llm, cache, around=around)
    doc_tree = doc_folders(workspace.tree.files)
    total = min(len(unknown), max_llm_statements)
    report("claims", 0, total)
    items: list[Item] = []
    read: list[list[ContextExcerpt]] = []  # each item's evidence as read, before redaction
    new = left = 0
    for i, statement in enumerate(unknown):
        if new >= max_llm_statements:
            left = len(unknown) - i
            break
        excerpts = await _evidence(state, repo, statement, symbols, doc_tree)
        if not excerpts:
            continue
        item = Item(statement, redact_excerpts(excerpts)[0] if redact else excerpts)
        if not judge.known(item):
            new += 1
            report("claims", new, total)
        items.append(item)
        read.append(excerpts)
    judged = await judge.judge(items)
    run.llm_statements, run.llm_calls, run.llm_error = len(items), judge.calls, judge.error
    if left and memo is not None:
        kept = f", and kept {len(checked)} verdicts from earlier runs" if checked else ""
        run.notes.append(
            f"The LLM checked {new} statements no earlier run had settled{kept}; up to {left} "
            f"more can be checked. Run again to check the next {min(left, max_llm_statements)} "
            "(`[drift] max_llm_statements` sets how many per run)."
        )
    for item, excerpts, result in zip(items, read, judged, strict=True):
        if result.skipped:
            run.llm_skipped += 1
            findings.append(
                DriftFinding(
                    claim=item.statement.text,
                    doc_file=item.statement.doc_file,
                    doc_line=item.statement.line,
                    status="not_found",
                    score=0.0,
                    reason=(
                        "Not checked: the language model was unavailable."
                        if judge.error
                        else "Not checked: the language model gave no usable answer."
                    ),
                    confidence="medium",
                )
            )
            continue
        shown = _shown(item.excerpts, result.file, result.start, result.end)
        if memo is not None:
            memo.remember(item.statement, excerpts, result, shown)
        decision = Remembered(
            result.verdict, result.reason, result.file, result.start, result.end, shown
        )
        checked.append((item.statement, decision))
    for s, decision in checked:
        status = {"incorrect": "contradicted", "correct": "supported"}.get(
            decision.verdict, "not_found"
        )
        findings.append(
            DriftFinding(
                claim=s.text,
                doc_file=s.doc_file,
                doc_line=s.line,
                status=status,  # type: ignore[arg-type]
                score=1.0 if status != "not_found" else 0.0,
                code_file=decision.file,
                code_start=decision.start,
                code_end=decision.end,
                code_excerpt=decision.excerpt or "",
                reason=decision.reason,
                kind="claim",
                # A model's reading of prose, confirmed twice, is still not hard evidence:
                # shown in reports, but a CI gate fails on it only with `--fail-on medium`.
                confidence="medium",
            )
        )
    report("done", len(findings), len(findings))
    return run


def symbols_from_source(root: Path, ignore_file: str = ".glowfinignore") -> Any:
    """A symbol table built by parsing the code directly (no index, no models)."""
    from glowfin.ingestion.parser import TreeSitterParser
    from glowfin.ingestion.walker import CODE_LANGUAGES, detect_language, iter_repo_files
    from glowfin.storage.symbols import DefRow, SymbolTable
    from glowfin.utils.ignore import IgnoreFilter

    parser = TreeSitterParser()
    defs: list[DefRow] = []
    for path in iter_repo_files(root, IgnoreFilter.for_repo(root, ignore_file)):
        rel = path.relative_to(root).as_posix()
        language = detect_language(rel, include_docs=False)
        if language not in CODE_LANGUAGES:
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if len(text) > 1_000_000:
            continue
        parsed = parser.parse_file(rel, text, language)
        defs += [
            DefRow(rel, d.name, d.parent, d.kind, d.start_line, d.end_line, None, d.signature)
            for d in parsed.walk()
        ]
    return SymbolTable(defs, [], [])


class OfflineState:
    """Just enough of the app state for the zero-token checks: config and a parsed symbol table
    (parsed only if a check needs it)."""

    def __init__(self, config: Any, root: Path) -> None:
        self.config = config
        self._root = root
        self._symbols: Any = None

    def symbol_table(self, _repo_id: str) -> Any:
        if self._symbols is None:
            self._symbols = symbols_from_source(self._root, self.config.index.ignore_file)
        return self._symbols


def needs_llm(statement: Statement) -> bool:
    """Whether a statement states something concrete enough to check (and is worth a call)."""
    *folders, name = statement.doc_file.lower().split("/")
    if name.startswith(_PROCESS_DOCS) or _PROCESS_FOLDERS.intersection(folders):
        return False
    text = statement.text
    if statement.block in _EXAMPLE_BLOCKS:
        return False
    if len(_WORD_RE.findall(_LINK_RE.sub("", text))) < 3:
        return False  # navigation: links with nothing to check between them
    if statement.in_code_block:
        if "#" not in text:
            return False  # a bare command: its names and flags were checked already
        text = text.split("#", 1)[1]
    if len(text.split()) < 3 and not statement.columns:
        return False
    return bool(_DIGIT_RE.search(text) or statement.code_spans or '"' in text)


async def _evidence(
    state: Any,
    repo: RepoRecord,
    statement: Statement,
    symbols: Any,
    docs: frozenset[str] = frozenset(),
) -> list[ContextExcerpt]:
    """The code a statement is about (see :mod:`glowfin.drift.evidence`), best first: the file
    its heading names, the definitions of the names it mentions, the code holding the exact
    text it names or most of the values it lists, then what search and the reranker find most
    related. Code only (docs can't
    be their own evidence), and tests only for docs about tests; long chunks are cut to the
    lines around what the statement names."""
    query = ": ".join(
        t for t in (statement.context, statement.parent, statement.lead, statement.text) if t
    )
    retriever = state.build_retriever(repo.id)
    store = retriever.store
    anchors = anchors_of(statement)
    candidates = await retriever.retrieve(query, top_k=20, code_only=True)
    chunks = []
    # A section headed by a file ("### scorer.py: Grounding scorer") is about that file: its
    # best-matching chunks come first, whatever else search finds.
    section = _heading_file(state, repo, statement.context)
    if section is not None:
        in_file = await asyncio.to_thread(store.file_chunks, section)
        if in_file:
            scored = await asyncio.to_thread(
                state.reranker.rerank_with_scores, query, in_file, _SECTION_CHUNKS
            )
            chunks += [c for c, _ in scored]
    if symbols is not None:
        ids = definitions_for(statement, symbols)[:_DEFINITION_CHUNKS]
        if ids:
            chunks += await asyncio.to_thread(store.get_by_ids, ids)
    rare: list[str] = []
    settings = setting_anchors(statement)
    if settings:
        found = await asyncio.to_thread(
            store.search_literals, settings, COMMON_ANCHOR_HITS + 1, where="category = 'code'"
        )
        found = [c for c in found if is_product_code(c.file_path, docs=docs)]
        if 0 < len(found) <= COMMON_ANCHOR_HITS:
            # Code that fills in defaults first (`defaults.go`, `SetDefaults`), then the shortest.
            chunks += sorted(
                found,
                key=lambda c: (
                    "default" not in f"{c.file_path} {c.symbol_name}".lower(),
                    len(c.body),
                ),
            )[:_SETTING_CHUNKS]
            rare += settings
    listed = listed_values(statement)
    if listed:
        groups = [quoted(v) for v in listed]
        at_least = max(3, len(listed) - 1)  # the docs may have missed or renamed one
        found = await asyncio.to_thread(
            store.search_together, groups, at_least, 10, where="category = 'code'"
        )
        if found:
            code = [c for c in found if not is_test_path(c.file_path)] or found
            chunks += sorted(code, key=lambda c: len(c.body))[:_LISTING_CHUNKS]
            rare += [text for group in groups for text in group]
    about_tests = is_test_path(statement.doc_file)
    if anchors:
        hits, found_rare = await _anchor_hits(store, anchors)
        # Tests and doc tooling are dropped below anyway: they mustn't take the places first.
        chunks += [c for c in hits if is_product_code(c.file_path, about_tests, docs)][
            :_ANCHOR_CHUNKS
        ]
        rare += found_rare
    if candidates:
        scored = await asyncio.to_thread(
            state.reranker.rerank_with_scores, query, candidates, _EVIDENCE_CHUNKS
        )
        threshold = state.reranker.relevance_threshold
        chunks += [c for c, score in scored if score >= threshold]
    chunks = [
        c
        for c in chunks
        if c.category == "code" and is_product_code(c.file_path, about_tests, docs)
    ]
    words = words_of(statement)
    unique = [
        focus(c, rare, words, _EVIDENCE_LINES) for c in {c.chunk_id: c for c in chunks}.values()
    ][: _EVIDENCE_CHUNKS + 2]
    return select_context(unique, max_tokens=_EVIDENCE_TOKENS, max_lines=_EVIDENCE_LINES)


async def _callers_of(
    state: Any, repo: RepoRecord, symbols: Any, file: str, start: int, end: int
) -> list[ContextExcerpt]:
    """The lines around the calls of the definition holding ``file:start-end``, outside tests:
    a caller may handle what the definition leaves out (a missing file, a default)."""
    if symbols is None:
        return []
    holding = [
        d
        for d in symbols.defs_in(file)
        if d.start <= start and end <= d.end and d.chunk_id and d.kind not in NON_CODE_KINDS
    ]
    if not holding:
        return []
    target = max(holding, key=lambda d: d.start)  # the innermost
    ids = symbols.callers(target.chunk_id, limit=4)
    if not ids:
        return []
    store = state.build_retriever(repo.id).store
    shown = []
    for chunk in await asyncio.to_thread(store.get_by_ids, ids):
        if is_test_path(chunk.file_path):
            continue
        calls = [
            r.line for r in symbols.refs_by_chunk.get(chunk.chunk_id, ()) if r.name == target.name
        ]
        if calls:
            shown.append(lines_around(chunk, calls[0], _CALLER_LINES))
    return select_context(shown[:2], max_tokens=400, max_lines=_CALLER_LINES)


def _uses_after(root: Path, file: str, start: int, end: int) -> list[ContextExcerpt]:
    """Where a value the lines ``start``-``end`` of ``file`` compute is used next, when the
    name holding it is specific (in a few lines of the file): what the code does with a flag
    it computes may be what the statement is about."""
    try:
        lines = split_lines(repo_file(root, file).read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return []
    names = {m.group(1) for line in lines[start - 1 : end] if (m := _ASSIGNED_RE.match(line))}
    shown: list[ContextExcerpt] = []
    for name in sorted(names):
        word = re.compile(rf"\b{re.escape(name)}\b")
        if sum(1 for line in lines if word.search(line)) > 5:
            continue  # `config`, `result`: used everywhere, says nothing
        below = range(end, min(len(lines), end + _USE_SEARCH_LINES))
        use = next((i for i in below if word.search(lines[i])), None)
        if use is None:
            continue
        lo, hi = max(end, use - _USE_CONTEXT), min(len(lines), use + _USE_CONTEXT + 1)
        language = Path(file).suffix.lstrip(".")
        shown.append(ContextExcerpt(file, lo + 1, hi, name, "use", language, tuple(lines[lo:hi])))
    return shown[:1]


async def _anchor_hits(store: Any, anchors: list[str]) -> tuple[list[IndexChunk], list[str]]:
    """Code chunks holding the most of a statement's rare anchors (see
    :func:`glowfin.drift.evidence.rank_anchor_hits`), and those anchors."""
    where = "category = 'code'"
    limit = COMMON_ANCHOR_HITS + 1
    found = await asyncio.gather(
        *(asyncio.to_thread(store.search_literals, [a], limit, where=where) for a in anchors)
    )
    counts = {a: len(hits) for a, hits in zip(anchors, found, strict=True)}
    hits = {c.chunk_id: c for group in found for c in group}
    return rank_anchor_hits(list(hits.values()), anchors, counts), rare_anchors(anchors, counts)


_SECTION_CHUNKS = 2
_FILE_NAME_RE = re.compile(
    r"(?<![\w/.-])((?:[\w.-]+/)*[\w-]+\." rf"{any_suffix(CODE_SUFFIXES)})(?![\w/-])"
)


def _heading_file(state: Any, repo: RepoRecord, context: str) -> str | None:
    """The one indexed source file the nearest heading that names a file is about, if any."""
    headings = context.split("columns:", 1)[0].split(" > ")
    for heading in reversed(headings):
        names = set(_FILE_NAME_RE.findall(heading))
        if not names:
            continue
        if len(names) != 1:
            return None
        name: str = names.pop().lstrip("./")
        files: list[str] = [r.path for r in state.metadata.list_files(repo.id)]
        if name in files:
            return name
        matches = [f for f in files if f.endswith("/" + name)]
        return matches[0] if len(matches) == 1 else None
    return None


def _shown(
    excerpts: list[ContextExcerpt], file: str | None, start: int | None, end: int | None
) -> str:
    if file is None or start is None or end is None:
        return ""
    for excerpt in excerpts:
        if excerpt.file_path == file and excerpt.start_line <= start <= excerpt.end_line:
            lines = excerpt.lines[start - excerpt.start_line : end - excerpt.start_line + 1]
            return "\n".join(lines[:20])
    return ""
