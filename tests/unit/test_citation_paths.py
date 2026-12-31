"""Citation paths survive generation, storage and rendering."""

import os
from pathlib import Path

import pytest

from glowfin.generation.answering import SentenceStream
from glowfin.generation.citations import resolve_sentence
from glowfin.generation.export import link_citations
from glowfin.generation.prompt import ContextExcerpt
from glowfin.generation.validator import (
    Citation,
    CitationValidator,
    normalize_citations,
    parse_citations,
)
from glowfin.utils.links import Forge


@pytest.mark.parametrize(
    ("path", "written"),
    [
        ("app/blog/[slug]/page.tsx", "app/blog/%5Bslug%5D/page.tsx::"),
        ("docs/Getting Started.md", "docs/Getting%20Started.md::"),
        ("a[b", "a%5Bb::"),
        ("a]b", "a%5Db::"),
        ("a:b", "a%3Ab::"),
        ("a%20 b", "a%2520%20b::"),
        ("100%.py", "100%.py:"),
        ("a%20b.md", "a%20b.md:"),
        ("main.py", "main.py:"),
    ],
)
def test_paths(path: str, written: str, tmp_path: Path) -> None:
    excerpt = ContextExcerpt(path, 1, 2, "", "", "", ("one", "two"))
    answer = resolve_sentence("It has two lines [C1:1-2].", [excerpt]).text
    assert answer == f"It has two lines [{written}1-2]."
    assert parse_citations(answer) == [Citation(path, 1, 2)]
    assert resolve_sentence(normalize_citations(answer), [excerpt]).text == answer
    if ":" in path and os.name == "nt":  # Windows cannot create this file.
        return
    file = tmp_path / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(excerpt.text, encoding="utf-8")
    for ref in ("C1", path, written[:-1]):
        stream = SentenceStream([excerpt], CitationValidator(tmp_path), [excerpt.span])
        stream.feed(f"It has two lines [{ref}:1-2].")
        assert stream.finish() == [answer]


def test_saved_citations() -> None:
    text = "[a%20b.md:1] [a%20b.md::1]"
    assert parse_citations(text) == [Citation("a%20b.md", 1, 1), Citation("a b.md", 1, 1)]
    assert link_citations(text, None, None) == "[a%20b.md:1] [a b.md:1]"
    forge = Forge("https://example.org/project", "github")
    assert link_citations(text, forge, "abc") == (
        "[a%20b.md:1](https://example.org/project/blob/abc/a%2520b.md#L1) "
        "[a b.md:1](https://example.org/project/blob/abc/a%20b.md#L1)"
    )


def test_displays_and_links_use_the_original_path() -> None:
    from glowfin.cli.answers import styled_answer
    from glowfin.explore.tours import _linked, _plain_citations
    from glowfin.utils.markdown import inert

    text = "[app/%5Bslug%5D%20%2520::1-2]"
    shown = "[app/[slug] %20:1-2]"

    def link(path: str, start: int, end: int = 2) -> str:
        assert (path, start, end) == ("app/[slug] %20", 1, 2)
        return "https://example.org/code"

    assert styled_answer(text, link).plain == shown
    assert styled_answer(f"`{text}`", link).plain == shown
    assert inert(f"`{text}`", link) == f"`{shown}`"
    assert _linked(text, link) == f"{shown}(https://example.org/code)"
    assert _linked(text, None) == shown
    assert _plain_citations(text) == "(lines 1-2)"
    assert inert(text, link) == r"[app/\[slug\] %20:1-2](https://example.org/code)"
    assert inert(text, lambda *_: None) == r"\[app/\[slug\] %20:1-2\]"


def test_drift_accepts_copied_headers_and_real_paths() -> None:
    from glowfin.drift.judge import _evidence
    from glowfin.generation.prompt import format_excerpt

    excerpt = ContextExcerpt("docs/a b", 1, 2, "", "", "", ("one", "two"))
    assert "C1: docs/a b lines" in format_excerpt(excerpt, "C1")
    header = format_excerpt(excerpt)
    assert "[docs/a%20b::1-2]" in header
    for text in (header, "[docs/a b:1-2]", "[C1:1-2]"):
        assert _evidence(text, [excerpt]) == excerpt.span


def test_slice_survives_verification_display_and_copy(tmp_path: Path) -> None:
    from glowfin.generation.citation_paths import display_citations

    excerpt = ContextExcerpt("my file.py", 1, 1, "", "", "", ("return items[1::2]",))
    (tmp_path / excerpt.file_path).write_text(excerpt.text, encoding="utf-8")
    stream = SentenceStream([excerpt], CitationValidator(tmp_path), [excerpt.span])
    answer = "It returns items[1::2] [my%20file.py::1]."
    stream.feed(answer)
    assert stream.finish() == [answer]
    assert stream.citations == [Citation("my file.py", 1, 1)]
    assert display_citations(answer) == "It returns items[1::2] [my file.py:1]."
    forge = Forge("https://example.org/project", "github")
    assert link_citations(answer, forge, "abc") == (
        "It returns items[1::2] [my file.py:1](https://example.org/project/blob/abc/my%20file.py#L1)."
    )


@pytest.mark.parametrize("text", ["items[1::2]", "[name::2]", "[a%25b::2]", "[a%2520b::2]"])
def test_unmarked_double_colons_are_plain_text(text: str) -> None:
    from glowfin.drift.judge import _evidence
    from glowfin.generation.citation_paths import display_citations

    assert parse_citations(text) == []
    assert display_citations(text) == text
    assert link_citations(text, None, None) == text
    variant = text.replace("::2", "::L2")
    assert normalize_citations(variant) == variant
    excerpt = ContextExcerpt("1", 1, 2, "", "", "", ("one", "two"))
    assert _evidence(text, [excerpt]) is None
