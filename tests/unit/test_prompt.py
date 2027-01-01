"""Unit tests for context selection and excerpt rendering in the grounded prompt."""

from __future__ import annotations

from dataclasses import replace

from glowfin.generation.prompt import build_user_message, format_excerpt, select_context
from glowfin.ingestion.chunker import IndexChunk


def _chunk(path: str, start: int, n_lines: int, width: int = 20) -> IndexChunk:
    body = "\n".join(f"line_{start + i} = {'x' * width}" for i in range(n_lines))
    return IndexChunk(
        file_path=path,
        symbol_name="f",
        symbol_type="function",
        signature="",
        docstring="",
        body=body,
        start_line=start,
        end_line=start + n_lines - 1,
        language="python",
        token_count=n_lines * 5,
    )


def test_excerpts_are_line_numbered_with_a_citable_header() -> None:
    (excerpt,) = select_context([_chunk("app/a.py", 9, 3)])
    rendered = format_excerpt(excerpt)
    assert rendered.splitlines()[0].startswith("### [app/a.py:9-11] f (function, python)")
    assert rendered.splitlines()[1].startswith(" 9 | line_9 =")
    assert rendered.splitlines()[3].startswith("11 | line_11 =")


def test_chunk_inside_an_earlier_excerpt_is_skipped() -> None:
    outer, inner = _chunk("app/a.py", 1, 30), _chunk("app/a.py", 5, 4)
    assert [e.span for e in select_context([outer, inner])] == [("app/a.py", 1, 30)]


def test_long_chunks_are_trimmed_and_the_span_shrinks_to_match() -> None:
    (excerpt,) = select_context([_chunk("app/a.py", 100, 200)], max_lines=50)
    assert excerpt.span == ("app/a.py", 100, 149)
    assert len(excerpt.lines) == 50


def test_budget_keeps_the_top_ranked_chunks() -> None:
    chunks = [_chunk(f"app/m{i}.py", 1, 40, width=60) for i in range(10)]
    excerpts = select_context(chunks, max_tokens=1000)
    assert 1 <= len(excerpts) < 10
    assert excerpts[0].file_path == "app/m0.py"
    assert sum(len(e.text) for e in excerpts) <= 1000 * 4


def test_user_message_ends_with_the_question() -> None:
    message = build_user_message("How does it work?", select_context([_chunk("a.py", 1, 2)]))
    assert message.rstrip().endswith("Question: How does it work?")
    assert "### C1: a.py lines 1-2" in message  # answers cite excerpts by id


def test_user_message_carries_earlier_turns_before_the_question() -> None:
    message = build_user_message(
        "and where is it called?",
        select_context([_chunk("a.py", 1, 2)]),
        history=[("what does f do?", "It adds numbers.")],
    )
    assert message.index("Q: what does f do?") < message.index("Question: and where is it called?")


def test_user_message_says_what_the_projects_terms_mean() -> None:
    message = build_user_message(
        "Why does the KCP wait?",
        select_context([_chunk("a.py", 1, 2)]),
        terms=["KCP means KubeadmControlPlane"],
    )
    assert message.endswith(
        "In this project, KCP means KubeadmControlPlane.\nQuestion: Why does the KCP wait?"
    )


def test_a_form_feed_in_a_chunk_stays_on_its_line() -> None:
    chunk = replace(_chunk("a.py", 1, 2), body="one\x0ctwo\nthree")
    (excerpt,) = select_context([chunk])
    assert excerpt.lines == ("one\x0ctwo", "three")
    assert excerpt.span == ("a.py", 1, 2)
