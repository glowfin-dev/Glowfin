"""Links in the documentation that lead nowhere since a commit moved or deleted their target.

Relative links (``[setup](../install.md)``, ``[api](api.md#client-options)``, reference
definitions, ``<a href>``) are followed from the linking file, the way GitHub and most
documentation sites resolve them. Leading nowhere is not enough to be reported: generated
reference pages, site routes (``/docs/concepts/``, ``../basics/``) and build outputs are never
in git, so following them through the repository finds nothing although they work on the site.
A link is reported only when git history vouches for it:

* **a file or folder**, when the target existed at an earlier commit and a commit deleted or
  moved it, and no ignore file covers it now (a page generated at build time). When git
  recorded a move, the new place is suggested and the fix rewrites the link;
* **a heading** (``#client-options``), when the target file is here, no heading or explicit
  anchor of it gives that id, and an earlier version of the file had a heading that did. The
  commit that renamed or removed the heading is shown; when it put exactly one heading in its
  place, still there today, the new anchor is suggested.

Anchors are computed the way GitHub (and Docusaurus, Hugo, VitePress) do, lower case with
punctuation dropped and each space a dash (``-1`` for a repeated heading), and the way
Python-Markdown (MkDocs) does, with runs of dashes and spaces collapsed; explicit ids
(``{#id}``, ``<a name>``, ``id="..."``) count too.

Inside a documentation site (a folder with ``mkdocs.yml``, ``book.toml``, a Hugo, Jekyll,
Docusaurus, VitePress, Astro or Sphinx configuration) links are the site's routes rather than
paths, so only links that name a file (``../guide/setup.md``, ``index.html`` for mdBook's
``index.md``) are followed there.
"""

from __future__ import annotations

import difflib
import posixpath
import re
from collections.abc import Iterable
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Literal
from urllib.parse import unquote

from glowfin.drift.statements import (
    _FENCE_RE,
    _GENERATED_MARK_RE,
    _set_aside_markup,
    ignore_markers,
    ignores_whole_file,
    marker_stands_alone,
)
from glowfin.utils.files import repo_file
from glowfin.utils.lines import split_lines

if TYPE_CHECKING:
    from pathlib import Path

    from glowfin.drift.docset import Tree
    from glowfin.drift.history import Commit, History

MARKDOWN = (".md", ".mdx", ".markdown")

_CODE_SPAN_RE = re.compile(r"(`+)(?:.+?)\1")
_COMMENT_RE = re.compile(r"<!--.*?-->")
# [text](target "title") and ![alt](target); the text may hold code spans and one level of
# brackets ("[`run()` [beta]](api.md)").
_INLINE_RE = re.compile(
    r"!?\[(?:[^\[\]\n]|\[[^\[\]\n]*\])*\]"
    r"\(\s*(<[^>\n]*>|[^()\s]+(?:\([^()\s]*\)[^()\s]*)*)(?:\s+(?:\"[^\"\n]*\"|'[^'\n]*'))?\s*\)"
)
_REFERENCE_RE = re.compile(r"^\s{0,3}\[[^\]\n]+\]:\s*(<[^>\n]*>|\S+)")
_HTML_RE = re.compile(r"<(?:a|img)\b[^>]*?\b(?:href|src)\s*=\s*[\"']([^\"']+)[\"']", re.I)
_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
# Anchors that aren't headings: lines of code on a forge (#L10-L20), text fragments.
_NOT_HEADING_RE = re.compile(r"^L\d+(?:C\d+)?(?:-L?\d+(?:C\d+)?)?$|:~:")

_ATX_RE = re.compile(r"^\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*$")
_SETEXT_RE = re.compile(r"^\s{0,3}(=+|-+)\s*$")
_EXPLICIT_ID_RE = re.compile(r"\s*\{\s*:?\s*#([^\s}]+)[^}]*\}\s*$")
_HTML_ID_RE = re.compile(r"\b(?:id|name)\s*=\s*[\"']([^\"']+)[\"']", re.I)
# Attribute lists anywhere in a line: "{#id}", "{: #id }", "[](){#id}" (mkdocs-autorefs).
_ATTR_ID_RE = re.compile(r"\{\s*:?\s*#([\w.:-]+)[^}\n]*\}")

# Files that make a folder the source of a documentation site, with the subfolder its pages
# live in ("" for the folder itself).
_SITE_FILES = {
    "mkdocs.yml": "docs",
    "mkdocs.yaml": "docs",
    "book.toml": "src",
    "hugo.toml": "content",
    "hugo.yaml": "content",
    "hugo.json": "content",
    "_config.yml": "",
    "docusaurus.config.js": "",
    "docusaurus.config.ts": "",
    "docusaurus.config.mjs": "",
    "astro.config.mjs": "",
    "astro.config.ts": "",
    "antora.yml": "",
}
_SITE_SOURCE_RE = re.compile(r"^\s*(?:docs_dir|src)\s*[:=]\s*[\"']?([^\"'\s#]+)", re.M)

Confidence = Literal["high", "medium", "low"]
_SIMILAR = 0.75  # how alike a new heading must be to the old one to be called its rename


@dataclass(frozen=True)
class DocLink:
    """One link of a documentation file, followed into the repository."""

    doc_file: str
    line: int  # 1-based
    target: str  # as written: "../setup.md#install"
    path: str  # the repository path it leads to (the doc itself for "#anchor")
    anchor: str  # "" when it has none
    absolute: bool  # written from the repository root ("/docs/setup.md")
    text: str  # the line it is on


@dataclass(frozen=True)
class BrokenLink:
    link: DocLink
    kind: Literal["file", "anchor"]
    commit: Commit | None  # None: broken by uncommitted changes
    suggestion: str | None  # the link target as it should be written now
    moved_to: str | None = None  # for a file: its new repository path
    heading: str = ""  # for an anchor: the heading that gave it
    new_heading: str = ""  # ...and the one the commit put in its place
    folder: bool = False
    confidence: Confidence = "high"

    @property
    def reason(self) -> str:
        link = self.link
        if self.kind == "file":
            what = "folder" if self.folder else "file"
            gone = f"moved to `{self.moved_to}`" if self.moved_to else "was removed"
            return f"The link to `{link.path}` leads nowhere: the {what} {gone}{self._when}."
        where = "this page" if link.path == link.doc_file else f"`{link.path}`"
        if self.new_heading:
            change = f"the heading “{self.heading}” was renamed “{self.new_heading}”"
        else:
            change = f"the heading “{self.heading}” was removed"
        return f"The link `#{link.anchor}` matches no heading of {where}: {change}{self._when}."

    @property
    def _when(self) -> str:
        c = self.commit
        if c is None:
            return " in uncommitted changes"
        subject = c.subject if len(c.subject) <= 72 else c.subject[:71].rstrip() + "…"
        return f" in {c.short} ({c.date}, “{subject}”)"


# --- reading links ----------------------------------------------------------------------------


def read_links(doc_file: str, text: str) -> list[DocLink]:
    """The relative links of one Markdown file, outside code, comments and ignored lines."""
    if not doc_file.endswith(MARKDOWN) or ignores_whole_file(text):
        return []
    raw = split_lines(text)
    lines = _set_aside_markup(doc_file, raw)
    out: list[DocLink] = []
    fence: str | None = None
    ignoring = generated = comment = ignore_next = False
    for number, line in enumerate(lines, start=1):
        fence_match = _FENCE_RE.match(line)
        if fence is not None:
            if (
                fence_match
                and fence_match.group(1).startswith(fence[0])
                and not fence_match.group(2)
            ):
                fence = None
            continue
        if fence_match:
            fence = fence_match.group(1)
            continue
        marker = _GENERATED_MARK_RE.search(line)
        if marker:
            generated = (marker.group(1) or marker.group(2) or "").lower() in {"begin", "start"}
            continue
        markers = ignore_markers(line)
        if "-start" in markers or "-end" in markers:
            # A start and an end on the same line skip just that line.
            ignoring = "-start" in markers and "-end" not in markers
            continue
        if generated or ignoring:
            continue
        if "" in markers:
            ignore_next = marker_stands_alone(line)
            continue
        if ignore_next and line.strip():
            ignore_next = False
            continue
        if line.startswith(("    ", "\t")) and not line.lstrip().startswith(("-", "*", "+", "[")):
            if not re.match(r"^\s*\d+[.)]\s", line) and _indented_code(lines, number - 1):
                continue
        line = _COMMENT_RE.sub(" ", line)
        if comment:
            if "-->" not in line:
                continue
            comment, line = False, line.split("-->", 1)[1]
        if "<!--" in line:
            comment, line = True, line.split("<!--", 1)[0]
        line = _CODE_SPAN_RE.sub(lambda m: " " * len(m.group(0)), line)
        targets = [m.group(1) for m in _INLINE_RE.finditer(line)]
        reference = _REFERENCE_RE.match(line)
        if reference:
            targets.append(reference.group(1))
        targets += _HTML_RE.findall(line)
        for target in targets:
            link = _follow(doc_file, number, target, raw[number - 1].strip())
            if link is not None:
                out.append(link)
    return out


def _indented_code(lines: list[str], index: int) -> bool:
    """Whether an indented line is a code block: after a blank line (or another code line),
    not inside a list."""
    i = index - 1
    while i >= 0 and lines[i].startswith(("    ", "\t")):
        i -= 1
    if i < 0 or lines[i].strip():
        return False  # continues a paragraph or a list item
    j = i
    while j >= 0 and not lines[j].strip():
        j -= 1
    return j < 0 or not re.match(r"^\s*(?:[-*+]|\d+[.)])\s", lines[j])


def _follow(doc_file: str, number: int, target: str, text: str) -> DocLink | None:
    written = target.strip()
    t = written[1:-1].strip() if written.startswith("<") and written.endswith(">") else written
    if not t or _SCHEME_RE.match(t) or t.startswith("//"):
        return None
    path, _, anchor = t.partition("#")
    path = path.split("?", 1)[0]
    if re.search(r"[{}$`*|\\\"'=()<>,;\s]", path) or re.search(r"[{}$`<>\s]", anchor):
        return None  # template syntax, code that looks like a link, placeholders
    path, anchor = unquote(path), unquote(anchor)
    if not path:
        return DocLink(doc_file, number, written, doc_file, anchor, False, text) if anchor else None
    absolute = path.startswith("/")
    base = [] if absolute else list(posixpath.dirname(doc_file).split("/"))
    parts = [p for p in base if p]
    for part in path.split("/"):
        if part == "..":
            if not parts:
                return None  # above the repository
            parts.pop()
        elif part not in ("", "."):
            parts.append(part)
    if not parts:
        return None
    return DocLink(doc_file, number, written, "/".join(parts), anchor, absolute, text)


# --- documentation sites ----------------------------------------------------------------------


def site_sources(tree: Tree, root: Path) -> set[str]:
    """Folders whose pages a documentation site builds (``""`` for the whole repository)."""
    out: set[str] = set()
    for path in tree.files:
        folder, name = posixpath.split(path)
        if name in _SITE_FILES:
            if name == "_config.yml" and not any(
                f.startswith(f"{folder}/_" if folder else "_") and f.endswith(MARKDOWN)
                for f in _under(tree, folder)
            ):
                continue  # a _config.yml with no Jekyll collections or layouts
            sub = _SITE_FILES[name]
            if name in {"mkdocs.yml", "mkdocs.yaml", "book.toml"}:
                try:
                    found = _SITE_SOURCE_RE.search(
                        repo_file(root, path).read_text(encoding="utf-8", errors="replace")
                    )
                except OSError:
                    found = None
                if found:
                    sub = found.group(1).strip("/")
            out.add(posixpath.join(folder, sub).strip("/") if sub else folder)
        elif name in {"config.toml", "config.yaml", "config.yml"} and (
            posixpath.join(folder, "content") in tree.dirs
            and (
                posixpath.join(folder, "layouts") in tree.dirs
                or posixpath.join(folder, "themes") in tree.dirs
            )
        ):
            out.add(posixpath.join(folder, "content").strip("/"))
        elif name.startswith("config.") and posixpath.basename(folder) == ".vitepress":
            out.add(posixpath.dirname(folder))
        elif name == "conf.py" and (
            posixpath.join(folder, "index.rst") in tree.files
            or posixpath.join(folder, "index.md") in tree.files
        ):
            out.add(folder)
    return out


def _under(tree: Tree, folder: str) -> Iterable[str]:
    prefix = f"{folder}/" if folder else ""
    return (f for f in tree.files if f.startswith(prefix))


def _in_site(doc_file: str, sites: set[str]) -> bool:
    return any(s == "" or doc_file.startswith(s + "/") for s in sites)


def _options(link: DocLink, in_site: bool) -> list[str] | None:
    """The repository paths that would make the link work, or None when it isn't checked."""
    name = posixpath.basename(link.path)
    has_extension = "." in name.lstrip(".")
    if in_site and (link.absolute or not has_extension):
        return None  # a route of the site
    options = [link.path]
    if name.endswith(".html"):  # mdBook and Sphinx link pages by their output name
        stem = link.path[: -len(".html")]
        options += [stem + ".md", stem + ".rst"]
        if name == "index.html":
            options.append(posixpath.join(posixpath.dirname(link.path), "README.md"))
    elif not has_extension:
        options += [link.path + ext for ext in MARKDOWN]
    return options


# --- anchors ----------------------------------------------------------------------------------


def _plain_heading(text: str) -> str:
    text = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", text)  # links and images: their text
    text = re.sub(r"<[^>]+>", "", text)  # HTML tags
    text = re.sub(r"(`+)(.+?)\1", r"\2", text)
    text = re.sub(r"(\*\*|__|~~)(.+?)\1", r"\2", text)
    text = re.sub(r"(?<!\w)([*_])(.+?)\1(?!\w)", r"\2", text)
    return text.strip()


def _github_slug(text: str) -> str:
    return re.sub(r"[^\w\- ]", "", text.lower()).replace(" ", "-")


def _collapsed_slug(text: str) -> str:
    return re.sub(r"[-\s]+", "-", re.sub(r"[^\w\s-]", "", text).strip().lower())


def headings(text: str) -> list[tuple[str, set[str]]]:
    """Each heading of a Markdown text with the anchors it gives (in document order)."""
    out: list[tuple[str, set[str]]] = []
    counts: dict[str, int] = {}
    fence: str | None = None
    lines = split_lines(text)
    for i, line in enumerate(lines):
        fence_match = _FENCE_RE.match(line)
        if fence is not None:
            if (
                fence_match
                and fence_match.group(1).startswith(fence[0])
                and not fence_match.group(2)
            ):
                fence = None
            continue
        if fence_match:
            fence = fence_match.group(1)
            continue
        title: str | None = None
        atx = _ATX_RE.match(line)
        if atx:
            title = atx.group(2)
        elif (
            i + 1 < len(lines)
            and _SETEXT_RE.match(lines[i + 1])
            and line.strip()
            and not line.startswith(("    ", "\t"))
            and not re.match(r"^\s*(?:[-*+>|]|\d+[.)])\s", line)
            and (lines[i + 1].strip()[0] == "=" or (i == 0 or not lines[i - 1].strip()))
        ):
            title = line
        if title is None:
            continue
        ids: set[str] = set()
        explicit = _EXPLICIT_ID_RE.search(title)
        if explicit:
            ids.add(explicit.group(1).lower())
            title = title[: explicit.start()]
        plain = _plain_heading(title)
        github = _github_slug(plain)
        n = counts.get(github, 0)
        counts[github] = n + 1
        ids |= {github if n == 0 else f"{github}-{n}", _collapsed_slug(plain)}
        out.append((plain, {i for i in ids if i}))
    return out


def anchors(text: str) -> set[str]:
    """Every id a link can jump to in a Markdown text: headings and explicit anchors."""
    found = {a for _, ids in headings(text) for a in ids}
    found |= {m.lower() for m in _HTML_ID_RE.findall(text)}
    found |= {m.lower() for m in _ATTR_ID_RE.findall(text)}
    return found


# --- the check --------------------------------------------------------------------------------


def check_links(
    docs: Iterable[tuple[str, str]], tree: Tree, history: History, root: Path
) -> list[BrokenLink]:
    """The links of ``docs`` (path, text) that history shows a commit broke (module docstring)."""
    sites = site_sources(tree, root)
    links = [link for path, text in docs for link in read_links(path, text)]
    texts = dict(docs)
    out: list[BrokenLink] = []

    def exists(path: str) -> bool:
        return path in tree.files or path in tree.dirs

    missing: dict[DocLink, list[str]] = {}
    with_anchor: list[DocLink] = []
    for link in links:
        options = _options(link, _in_site(link.doc_file, sites))
        if options is None:
            continue
        if any(exists(o) for o in options):
            target = next(o for o in options if exists(o))
            if link.anchor and target.endswith(MARKDOWN) and target in tree.files:
                with_anchor.append(replace(link, path=target))
            continue
        if link.anchor and link.path == link.doc_file:
            continue
        missing[link] = options
    if missing:
        ignored = history.ignored(o for options in missing.values() for o in options)
        missing = {k: v for k, v in missing.items() if not any(o in ignored for o in v)}
        removed = history.path_removals({o for options in missing.values() for o in options})
        for link, options in missing.items():
            hit = next((o for o in options if o in removed), None)
            if hit is None:
                continue  # never here: a route, a generated page, a typo from the start
            removal = removed[hit]
            moved = (
                removal.renamed_to if removal.renamed_to and exists(removal.renamed_to) else None
            )
            out.append(
                BrokenLink(
                    link,
                    "file",
                    removal.commit,
                    _rewritten(link, moved) if moved and hit == link.path else None,
                    moved_to=moved,
                    folder=moved in tree.dirs if moved else "." not in posixpath.basename(hit),
                )
            )
    out += _broken_anchors(with_anchor, texts, history, root)
    return out


def _rewritten(link: DocLink, new_path: str) -> str:
    """The link target pointing at ``new_path`` instead, written the way the docs wrote it."""
    if link.absolute:
        target = "/" + new_path
    else:
        target = posixpath.relpath(new_path, posixpath.dirname(link.doc_file) or ".")
        written = link.target.strip("<>")
        if written.startswith("./") and not target.startswith("../"):
            target = "./" + target
    return target + (f"#{link.anchor}" if link.anchor else "")


def _broken_anchors(
    links: list[DocLink], texts: dict[str, str], history: History, root: Path
) -> list[BrokenLink]:
    by_file: dict[str, list[DocLink]] = {}
    now: dict[str, set[str]] = {}
    for link in links:
        if not link.anchor or _NOT_HEADING_RE.search(link.anchor):
            continue
        if link.path not in now:
            text = texts.get(link.path)
            if text is None:
                try:
                    text = repo_file(root, link.path).read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
            texts[link.path] = text
            now[link.path] = anchors(text)
        if link.anchor.lower() not in now[link.path]:
            by_file.setdefault(link.path, []).append(link)
    out: list[BrokenLink] = []
    for path, group in by_file.items():
        wanted = {link.anchor.lower() for link in group}
        found = _last_had(path, wanted, history)
        current = headings(texts[path])
        for link in group:
            hit = found.get(link.anchor.lower())
            if hit is None:
                continue  # no version of the file had it: not drift
            commit_sha, before, after = hit
            heading, new_heading = _renamed(link.anchor.lower(), before, after)
            if not heading:
                continue
            suggestion = None
            if new_heading:
                new_ids = next((ids for h, ids in current if h == new_heading), None)
                anchor = _same_style(link.anchor.lower(), heading, new_heading, new_ids or set())
                if anchor:
                    base = link.target.strip("<>").split("#", 1)[0]
                    suggestion = f"{base}#{anchor}"
                else:
                    new_heading = ""  # renamed again since: no certain anchor
            out.append(
                BrokenLink(
                    link,
                    "anchor",
                    history.commit(commit_sha) if commit_sha else None,
                    suggestion,
                    heading=heading,
                    new_heading=new_heading,
                    confidence="medium",
                )
            )
    return out


def _same_style(anchor: str, heading: str, new_heading: str, new_ids: set[str]) -> str | None:
    """The new heading's anchor, computed the way the old link's was (GitHub's, or
    Python-Markdown's collapsed dashes), if the current file gives it."""
    collapsed = _collapsed_slug(new_heading)
    if anchor == _collapsed_slug(heading) and anchor != _github_slug(heading):
        return collapsed if collapsed in new_ids else None
    github = _github_slug(new_heading)
    repeated = re.compile(rf"{re.escape(github)}(?:-\d+)?")
    found = sorted((i for i in new_ids if repeated.fullmatch(i)), key=len)
    return found[0] if found else None


def _last_had(
    path: str, wanted: set[str], history: History
) -> dict[str, tuple[str | None, str, str]]:
    """For each anchor of ``wanted`` that an earlier version of ``path`` had: the commit that
    took it away (None: uncommitted changes) and the file's text just before and after."""
    versions = history.versions(path)
    found: dict[str, tuple[str | None, str, str]] = {}
    remaining = set(wanted)
    texts: dict[str, str] = {}
    batch = 16
    for start in range(0, len(versions), batch):
        chunk = versions[start : start + batch + 1]
        for sha, data in history.blobs(b for _, b in chunk).items():
            texts[sha] = data.decode("utf-8", "replace")
        for i in range(start, min(start + batch, len(versions))):
            _, blob = versions[i]
            if not blob or blob not in texts:
                continue
            have = anchors(texts[blob]) & remaining
            for anchor in have:
                if i == 0:
                    after = _read_now(history, path)
                    found[anchor] = (None, texts[blob], after)
                else:
                    newer_commit, newer_blob = versions[i - 1]
                    found[anchor] = (newer_commit, texts[blob], texts.get(newer_blob, ""))
            remaining -= have
        if not remaining:
            break
    return found


def _read_now(history: History, path: str) -> str:
    try:
        return repo_file(history.root, path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _renamed(anchor: str, before: str, after: str) -> tuple[str, str]:
    """The heading of ``before`` that gave ``anchor``, and the heading ``after`` put in its
    place ("" when it was removed, or replaced by several)."""
    old = headings(before)
    new = headings(after)
    index = next((k for k, (_, ids) in enumerate(old) if anchor in ids), None)
    if index is None:
        return "", ""
    heading = old[index][0]
    matcher = difflib.SequenceMatcher(a=[h for h, _ in old], b=[h for h, _ in new], autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag != "replace" or not i1 <= index < i2:
            continue
        if i2 - i1 == j2 - j1:  # one heading for another, in place
            return heading, new[j1 + index - i1][0]
        # Several changed at once ("Git repository" -> "Git or OCI repository" plus two new
        # sections): the one clearly closest to the old wording, if there is one.
        scored = sorted(
            (
                (difflib.SequenceMatcher(a=heading.lower(), b=h.lower()).ratio(), h)
                for h, _ in new[j1:j2]
            ),
            reverse=True,
        )
        if scored and scored[0][0] >= _SIMILAR and (len(scored) == 1 or scored[1][0] < _SIMILAR):
            return heading, scored[0][1]
    return heading, ""
