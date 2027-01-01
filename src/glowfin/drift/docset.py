"""Which documentation describes the code as it is now.

A repository's Markdown is not all one kind of document. Most false drift alarms come from
checking text that was never meant to match today's code: the docs of an older release kept for
its users, translations of the English pages, design proposals written before the code existed,
changelogs and migration guides that name removed things on purpose, blog posts, generated
references, templates for other people's projects, and test fixtures. :func:`classify` gives each
documentation file a :class:`DocRole` from its path (and, for generated files, its first lines);
only :data:`CHECKED_ROLES` are checked.

A repository can correct the classification in its ``.glowfin.toml``::

    [drift]
    exclude = ["docs/legacy/**"]          # never check these
    include = ["docs/proposals/accepted/**"]  # check these whatever their path says
    roles = { "site/content/en/archive/**" = "versioned" }

and dismiss findings it has looked at, by their ID (fingerprint), with the reason::

    [drift.dismissed]
    "9718b996513b22d3" = "The old name is quoted on purpose: it is the migration example."
"""

from __future__ import annotations

import fnmatch
import re
import tomllib
from dataclasses import dataclass
from enum import StrEnum
from functools import lru_cache
from pathlib import Path, PurePosixPath
from typing import Any

from glowfin.utils.lines import split_lines
from glowfin.utils.logger import get_logger

logger = get_logger("drift.docset")

DOC_EXTENSIONS = frozenset({".md", ".markdown", ".mdx", ".rst", ".adoc"})


class DocRole(StrEnum):
    CURRENT = "current"  # describes the code as it is now
    PROCESS = "process"  # how to contribute, release, report security issues
    VERSIONED = "versioned"  # the docs of an older release, kept as they were
    TRANSLATION = "translation"  # a translation of another page
    DESIGN = "design"  # proposals, KEPs, RFCs, ADRs, roadmaps: plans, not descriptions
    HISTORY = "history"  # changelogs, release notes, migration and upgrade guides
    BLOG = "blog"
    AGENT = "agent"  # instructions for coding agents (AGENTS.md, CLAUDE.md, .cursor/rules, ...)
    GENERATED = "generated"  # written by a tool from the code; regenerate rather than edit
    TEMPLATE = "template"  # issue templates, scaffolds for new projects
    FIXTURE = "fixture"  # test data
    VENDORED = "vendored"  # someone else's docs, copied in with their code
    LEGAL = "legal"  # licences, notices, authors
    EXCLUDED = "excluded"  # left out by the repository's own `[drift] exclude`


CHECKED_ROLES = frozenset({DocRole.CURRENT, DocRole.PROCESS, DocRole.AGENT})

# Roles whose text describes the code as it is now: the value checks read them, and a finding in
# them can be "high" confidence. (A contributing guide is checked, but a name in it may be
# about someone else's tool.)
CURRENT_ROLES = frozenset({DocRole.CURRENT, DocRole.AGENT})

# Why a role is skipped, for reports ("Skipped 129 translations"): one, then several.
ROLE_LABELS: dict[DocRole, tuple[str, str]] = {
    DocRole.VERSIONED: ("doc of an older release", "docs of older releases"),
    DocRole.TRANSLATION: ("translation", "translations"),
    DocRole.DESIGN: ("proposal or design doc", "proposals and design docs"),
    DocRole.HISTORY: ("changelog or migration guide", "changelogs and migration guides"),
    DocRole.BLOG: ("blog post", "blog posts"),
    DocRole.GENERATED: ("generated reference", "generated references"),
    DocRole.TEMPLATE: ("template", "templates"),
    DocRole.FIXTURE: ("test fixture", "test fixtures"),
    DocRole.VENDORED: ("vendored doc", "vendored docs"),
    DocRole.LEGAL: ("licence or notice", "licences and notices"),
    DocRole.EXCLUDED: ("file excluded in .glowfin.toml", "files excluded in .glowfin.toml"),
}


def role_label(role: str, count: int) -> str:
    """``"3 translations"``, ``"1 translation"``; unknown roles are shown as they are."""
    try:
        one, many = ROLE_LABELS[DocRole(role)]
    except (ValueError, KeyError):
        return f"{count} {role}"
    return f"{count} {one if count == 1 else many}"


@dataclass(frozen=True)
class DocFile:
    path: str
    role: DocRole
    why: str = ""  # what decided the role (a directory, a file name, a marker)
    version: str | None = None  # for versioned docs: the release they describe

    @property
    def checked(self) -> bool:
        return self.role in CHECKED_ROLES


# Files that coding agents read and follow (Claude Code, Codex and other AGENTS.md readers, Gemini
# CLI, Copilot, Cursor, Windsurf, Cline). The three Markdown names count at any depth, since
# agents read the one nearest the file they work on.
_AGENT_FILE_NAMES = frozenset(
    {"AGENTS.md", "CLAUDE.md", "GEMINI.md", ".windsurfrules", ".clinerules"}
)
_COPILOT_INSTRUCTIONS = ".github/copilot-instructions.md"


def _inside(parts: tuple[str, ...], *folder: str) -> bool:
    """Whether the directory names ``folder`` follow each other in ``parts`` (``.cursor/rules``)."""
    n = len(folder)
    return any(parts[i : i + n] == folder for i in range(len(parts) - n + 1))


def is_copilot_instructions(path: str) -> bool:
    """Copilot's path-specific instructions: ``*.instructions.md`` under ``.github/instructions/``.
    Nested ``.github`` folders count too, since Copilot CLI reads them."""
    pure = PurePosixPath(path)
    return pure.name.endswith(".instructions.md") and _inside(
        pure.parts[:-1], ".github", "instructions"
    )


def is_windsurf_rule(path: str) -> bool:
    """A Windsurf rule: a ``.md`` file in a ``.windsurf/rules/`` folder, at any depth."""
    pure = PurePosixPath(path)
    return pure.suffix.lower() == ".md" and _inside(pure.parts[:-1], ".windsurf", "rules")


def is_agent_file(path: str) -> bool:
    """Instructions for AI coding agents: ``AGENTS.md``, ``CLAUDE.md``, ``GEMINI.md``,
    ``.github/copilot-instructions.md``, ``.github/instructions/**/*.instructions.md``,
    ``.cursor/rules/*.md`` and ``*.mdc``, ``.windsurf/rules/*.md``, ``.windsurfrules`` and
    ``.clinerules`` (a file, or a folder of rule files)."""
    pure = PurePosixPath(path)
    if pure.name in _AGENT_FILE_NAMES or path == _COPILOT_INSTRUCTIONS or is_windsurf_rule(path):
        return True
    if is_copilot_instructions(path):
        return True
    folders = pure.parts[:-1]
    suffix = pure.suffix.lower()
    if suffix in {".md", ".mdc"} and _inside(folders, ".cursor", "rules"):
        return True
    return suffix in {".md", ".txt"} and ".clinerules" in folders


_VENDORED_DIRS = frozenset(
    "vendor vendored third_party third-party thirdparty node_modules bower_components "
    "site-packages .venv venv external extern".split()
)
_FIXTURE_DIRS = frozenset(
    "test tests testing testdata test-data test_data testsuite test-suite fixtures fixture "
    "__tests__ __fixtures__ __snapshots__ snapshots e2e integration-tests".split()
)
_DESIGN_DIRS = frozenset(
    "proposals proposal keps kep rfcs rfc adr adrs decisions design designs design-docs "
    "design_docs enhancements architecture-decisions roadmap".split()
)
_HISTORY_DIRS = frozenset(
    "changelog changelogs changes release-notes releasenotes release_notes releases news "
    "migration migrations upgrade upgrading whatsnew whats-new deprecations".split()
)
_BLOG_DIRS = frozenset("blog blogs posts _posts articles announcements press".split())
_TEMPLATE_DIRS = frozenset(
    "templates template scaffold scaffolds skeleton boilerplate starter starters cookiecutter "
    "issue_template pull_request_template".split()
)
_VERSIONED_DIRS = frozenset(
    "versioned_docs versioned_sidebars versions archive archived old-docs legacy-docs".split()
)
_VERSION_RE = re.compile(r"^(?:v|version-|release-)?(\d+\.\d+(?:\.\d+)?)(?:\.x)?$", re.IGNORECASE)

_PROCESS_STEMS = (
    "contributing",
    "contribute",
    "security",
    "code_of_conduct",
    "code-of-conduct",
    "conduct",
    "governance",
    "maintainers",
    "maintaining",
    "owners",
    "support",
    "reviewing",
    "releasing",
    "release-process",
    "release_process",
)
_HISTORY_STEMS = (
    "changelog",
    "changes",
    "history",
    "news",
    "release-notes",
    "release_notes",
    "releasenotes",
    "whatsnew",
    "whats-new",
    "migration",
    "migrating",
    "migrate",
    "upgrading",
    "upgrade",
    "breaking-changes",
    "breaking_changes",
    "deprecations",
)
_LEGAL_STEMS = (
    "license",
    "licence",
    "copying",
    "notice",
    "authors",
    "contributors",
    "patents",
    "trademark",
    "funding",
    "citation",
)
_DESIGN_STEMS = ("roadmap", "proposal", "kep-", "rfc-", "adr-")

# Language codes used as translation directories or file suffixes. Two-letter codes that are
# also ordinary directory names ("id", "it", "is") only count next to an English sibling.
_LANG_RE = re.compile(
    r"^(?:zh(?:[-_](?:cn|tw|hk|hans|hant|sg))?|ja|ko|ru|uk|tr|es|fr|de|it|pt(?:[-_]br|[-_]pt)?|"
    r"fa|vi|pl|id|ar|he|nl|sv|cs|hu|ro|el|bn|hi|th|ms|nb|no|da|fi|bg|sr|hr|sk|sl|lt|lv|et|"
    r"ca|eu|gl|az|ka|hy|kk|uz|ur|ta|te|ml|mr|em)$",
    re.IGNORECASE,
)
_UNAMBIGUOUS_LANG_RE = re.compile(r"^(?:zh(?:[-_]\w+)?|ja|ko|ru|pt[-_]br|uk|fa)$", re.IGNORECASE)
_LANG_SUFFIX_RE = re.compile(
    r"^(?P<base>.+?)[._-](?P<lang>zh(?:[-_](?:cn|tw|hk|hans|hant))?|ja|ko|ru|uk|tr|es|fr|de|"
    r"pt(?:[-_]br)?|fa|vi|pl|it|id)$",
    re.IGNORECASE,
)
_TEMPLATE_EXTS = (".gotmpl", ".tmpl", ".tpl", ".j2", ".jinja", ".in")
_GENERATED_RE = re.compile(
    r"do not edit|auto-?generated|automatically generated|code generated by|"
    r"generated (?:by|with|from) (?:the )?\S+|this (?:file|page) (?:is|was) generated",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Tree:
    """The repository's files and directories, for the checks that need their neighbours."""

    files: frozenset[str] = frozenset()
    dirs: frozenset[str] = frozenset()

    @classmethod
    def of(cls, files: set[str] | frozenset[str] | list[str]) -> Tree:
        dirs: set[str] = set()
        for f in files:
            parts = f.split("/")[:-1]
            dirs.update("/".join(parts[: i + 1]) for i in range(len(parts)))
        return cls(frozenset(files), frozenset(dirs))


class DriftConfigError(ValueError):
    """A ``[drift]`` value that cannot be used. The message names the key and the file."""


def _patterns(drift: dict[str, Any], key: str, path: Path) -> tuple[str, ...]:
    """The patterns of one ``[drift]`` list; a single string is a list of one."""
    value = drift.get(key)
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,)
    if isinstance(value, (list, tuple)) and all(isinstance(p, str) for p in value):
        return tuple(value)
    raise DriftConfigError(f"{path.name}: [drift] {key} must be a list of patterns, or one pattern")


@dataclass(frozen=True)
class DocRules:
    """A repository's own corrections (``[drift]`` in its ``.glowfin.toml``)."""

    include: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()
    roles: tuple[tuple[str, DocRole], ...] = ()
    dismissed: tuple[tuple[str, str], ...] = ()  # (finding ID, why), reviewed in the repository

    @classmethod
    def load(cls, root: Path) -> DocRules:
        for name in (".glowfin.toml", ".repolens.toml"):
            path = root / name
            if not path.is_file():
                continue
            try:
                data: dict[str, Any] = tomllib.loads(path.read_text(encoding="utf-8"))
            except (OSError, tomllib.TOMLDecodeError) as exc:
                logger.warning("Ignoring %s: %s", path, exc)
                return cls()
            drift = data.get("drift", {})
            if not isinstance(drift, dict):
                raise DriftConfigError(f"{path.name}: [drift] must be a table of settings")
            role_table = drift.get("roles") or {}
            if not isinstance(role_table, dict):
                raise DriftConfigError(
                    f"{path.name}: [drift] roles must be a table of pattern = role"
                )
            roles = []
            for pattern, role in role_table.items():
                try:
                    roles.append((str(pattern), DocRole(str(role))))
                except ValueError:
                    logger.warning("Unknown doc role %r for %r in %s", role, pattern, path)
            dismissed = drift.get("dismissed") or {}
            if isinstance(dismissed, list):  # IDs without reasons
                if not all(isinstance(item, str) for item in dismissed):
                    raise DriftConfigError(
                        f"{path.name}: [drift] dismissed must be a list of finding IDs"
                    )
                dismissed = dict.fromkeys(dismissed, "")
            elif not isinstance(dismissed, dict):
                raise DriftConfigError(
                    f"{path.name}: [drift] dismissed must be a table of ID = reason, "
                    "or a list of IDs"
                )
            return cls(
                include=_patterns(drift, "include", path),
                exclude=_patterns(drift, "exclude", path),
                roles=tuple(roles),
                dismissed=tuple((str(k).strip(), str(v)) for k, v in dismissed.items()),
            )
        return cls()


def repo_dismissals(root: str | Path) -> dict[str, str]:
    """The findings a repository dismissed in its ``.glowfin.toml``: ID -> reason."""
    return {fid: why for fid, why in DocRules.load(Path(root)).dismissed if fid}


@lru_cache(maxsize=1024)
def _double_star_variants(pattern: str) -> tuple[str, ...]:
    """``pattern`` with each ``**/`` kept or left out, since each one is zero or more folders and
    ``fnmatch`` wants at least one. Only for the first 8: each doubles the variants."""
    *parts, last = pattern.split("**/", 8)
    variants = [""]
    for part in parts:
        variants = [f"{v}{part}{folders}" for v in variants for folders in ("**/", "")]
    return tuple(v + last for v in variants)


def _matches(path: str, pattern: str) -> bool:
    pattern = pattern.removeprefix("./")
    if pattern.endswith("/"):
        pattern += "**"
    return any(fnmatch.fnmatchcase(path, variant) for variant in _double_star_variants(pattern))


def glob_matches(path: str, pattern: str) -> bool:
    """Whether a repo-relative ``path`` matches a glob such as ``src/**/*.py`` or ``*.tsx`` (a
    pattern without a folder matches at any depth, as in the rule files of coding agents)."""
    return _matches(path, pattern)


def classify(
    path: str,
    tree: Tree | None = None,
    head: str = "",
    rules: DocRules | None = None,
) -> DocFile:
    """The role of the documentation file ``path`` (repo-relative, ``/``-separated).

    ``tree`` (the repository's files) lets translations be told apart from ordinary directories
    that happen to look like a language code; ``head`` (the file's first lines) finds generated
    files."""
    rules = rules or DocRules()
    tree = tree or Tree()
    for pattern in rules.exclude:
        if _matches(path, pattern):
            return DocFile(path, DocRole.EXCLUDED, f"excluded by {pattern!r}")
    for pattern, role in rules.roles:
        if _matches(path, pattern):
            return DocFile(path, role, f"set by {pattern!r}")
    for pattern in rules.include:
        if _matches(path, pattern):
            return DocFile(path, DocRole.CURRENT, f"included by {pattern!r}")

    pure = PurePosixPath(path)
    dirs = [d.lower() for d in pure.parts[:-1]]
    stem = pure.stem.lower()
    if is_copilot_instructions(path):
        # Subfolders here are topics (`testing/`, `design/`), not kinds of document.
        dirs = dirs[: dirs.index(".github")]

    for d in dirs:
        if d in _VENDORED_DIRS:
            return DocFile(path, DocRole.VENDORED, f"{d}/")
    agent = is_agent_file(path)
    if (path.startswith(".github/") and not agent) or any(
        d in _TEMPLATE_DIRS or d.startswith("template-") for d in dirs
    ):
        return DocFile(path, DocRole.TEMPLATE, "template directory")
    for d in dirs:
        if d in _FIXTURE_DIRS:
            return DocFile(path, DocRole.FIXTURE, f"{d}/")
    for i, d in enumerate(dirs):
        if _is_language_dir(pure.parts[: i + 1], d, tree):
            return DocFile(path, DocRole.TRANSLATION, f"{d}/")
    lang = _LANG_SUFFIX_RE.match(pure.stem)
    if lang and _has_sibling(pure, lang.group("base"), tree):
        return DocFile(path, DocRole.TRANSLATION, f"{lang.group('lang')} translation")
    for d in dirs:
        version = _VERSION_RE.match(d)
        if version:
            return DocFile(path, DocRole.VERSIONED, f"{d}/", version.group(1))
        if d in _VERSIONED_DIRS:
            return DocFile(path, DocRole.VERSIONED, f"{d}/")
    for d in dirs:
        if d in _DESIGN_DIRS:
            return DocFile(path, DocRole.DESIGN, f"{d}/")
        if d in _HISTORY_DIRS:
            return DocFile(path, DocRole.HISTORY, f"{d}/")
        if d in _BLOG_DIRS:
            return DocFile(path, DocRole.BLOG, f"{d}/")
    if agent:  # after the folder rules, before the file-name rules: changelog.mdc is a rule
        if head and _GENERATED_RE.search(_comment_lines(head)):
            return DocFile(path, DocRole.GENERATED, "generated-file marker")
        return DocFile(path, DocRole.AGENT, pure.name)
    if stem.startswith(_LEGAL_STEMS):
        return DocFile(path, DocRole.LEGAL, pure.name)
    if stem.startswith(_HISTORY_STEMS):
        return DocFile(path, DocRole.HISTORY, pure.name)
    if stem.startswith(_DESIGN_STEMS):
        return DocFile(path, DocRole.DESIGN, pure.name)
    if head and _GENERATED_RE.search(_comment_lines(head)):
        return DocFile(path, DocRole.GENERATED, "generated-file marker")
    template = next((f"{path}{ext}" for ext in _TEMPLATE_EXTS if f"{path}{ext}" in tree.files), "")
    if template:  # helm-docs README.md.gotmpl, README.md.tmpl, README.md.j2: rendered by a tool
        return DocFile(path, DocRole.GENERATED, f"rendered from {PurePosixPath(template).name}")
    if stem.startswith(_PROCESS_STEMS):
        return DocFile(path, DocRole.PROCESS, pure.name)
    return DocFile(path, DocRole.CURRENT)


def _is_language_dir(parts: tuple[str, ...], name: str, tree: Tree) -> bool:
    """A directory named like a language code, next to an English one (``docs/zh`` beside
    ``docs/en``); without the tree, only codes that are rarely anything else."""
    if not _LANG_RE.match(name) or name in {"en", "en-us", "en_us"}:
        return False
    if not tree.dirs:
        return bool(_UNAMBIGUOUS_LANG_RE.match(name))
    parent = "/".join(parts[:-1])
    prefix = f"{parent}/" if parent else ""
    return any(f"{prefix}{en}" in tree.dirs for en in ("en", "en-us", "en_us", "en-US", "EN"))


def _has_sibling(pure: PurePosixPath, base: str, tree: Tree) -> bool:
    """``README.zh-CN.md`` is a translation when ``README.md`` is next to it."""
    if not tree.files:
        return True
    parent = str(pure.parent)
    prefix = "" if parent == "." else f"{parent}/"
    return any(f"{prefix}{base}{ext}" in tree.files for ext in (*DOC_EXTENSIONS, ".MD"))


def _comment_lines(head: str) -> str:
    """The parts of a file's first lines where a generator leaves its marker: HTML comments,
    front matter and the first line."""
    lines = split_lines(head)[:15]
    picked = [lines[0]] if lines else []
    in_comment = in_front = False
    for i, line in enumerate(lines):
        stripped = line.strip()
        if i == 0 and stripped in {"---", "+++"}:
            in_front = True
            continue
        if in_front:
            if stripped in {"---", "+++"}:
                in_front = False
            picked.append(line)
            continue
        if "<!--" in stripped or in_comment or stripped.startswith((".. ", "[//]: #")):
            picked.append(line)
            in_comment = "-->" not in stripped
    return "\n".join(picked)


def is_doc_path(path: str) -> bool:
    """Documentation (Markdown, reStructuredText, AsciiDoc, ``README.txt``-style files and the
    instruction files of coding agents), as opposed to everything that can define a name (code,
    configuration, build files)."""
    if is_agent_file(path):
        return True
    pure = PurePosixPath(path)
    suffix = pure.suffix.lower()
    if suffix in DOC_EXTENSIONS:
        return True
    return suffix == ".txt" and pure.stem.upper().startswith(("README", "INSTALL", "USAGE"))
