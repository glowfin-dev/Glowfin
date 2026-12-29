"""Unit tests for excerpt-id citations and sentence-by-sentence verification."""

from __future__ import annotations

from pathlib import Path

from glowfin.generation.answering import SentenceStream
from glowfin.generation.citations import narrow, repair_uncited, resolve_sentence
from glowfin.generation.prompt import ContextExcerpt
from glowfin.generation.validator import CitationValidator

SOURCE = [
    "def load(path):",  # 10
    "    text = read(path)",
    "    data = parse(text)",
    "    return data",
    "",
    "",
    "def parse(text):",  # 16
    *[f"    step_{i} = text.strip()" for i in range(20)],
    "    return toml.loads(text)",  # 37
]


def _excerpts() -> list[ContextExcerpt]:
    load = ContextExcerpt("cfg.py", 10, 13, "load", "function", "python", tuple(SOURCE[0:4]))
    parse = ContextExcerpt("cfg.py", 16, 37, "parse", "function", "python", tuple(SOURCE[6:]))
    return [load, parse]


def test_ids_become_file_spans_clamped_to_the_excerpt() -> None:
    result = resolve_sentence("`load` reads the file first [C1:10-11].", _excerpts())
    assert result.text == "`load` reads the file first [cfg.py:10-11]."
    clamped = resolve_sentence("`load` returns the parsed data [C1:12-40].", _excerpts())
    assert clamped.text == "`load` returns the parsed data [cfg.py:12-13]."
    assert clamped.clamped == 1


def test_unknown_ids_are_dropped_and_several_ids_in_one_bracket_work() -> None:
    result = resolve_sentence("It parses the text [C1:12, C9:3].", _excerpts())
    assert result.text == "It parses the text [cfg.py:12]."
    assert result.unknown_refs == ["C9"]


def test_line_numbers_without_an_id_go_to_the_one_excerpt_holding_them() -> None:
    result = resolve_sentence("`parse` ends with `toml.loads` [C36-37].", _excerpts())
    assert result.text == "`parse` ends with `toml.loads` [cfg.py:36-37]."
    # Lines no excerpt holds are left out, not shown as text.
    missing = resolve_sentence("It is cached [C80-90].", _excerpts())
    assert missing.text == "It is cached."
    assert missing.unknown_refs == ["[C80-90]"]


def test_wide_citations_are_narrowed_to_the_lines_named() -> None:
    result = resolve_sentence("`parse` ends by calling `toml.loads` [C2].", _excerpts())
    assert result.text == "`parse` ends by calling `toml.loads` [cfg.py:37]."
    assert result.narrowed == 1


def test_uncited_sentence_is_repaired_only_when_unambiguous() -> None:
    repaired = repair_uncited("`load` calls `read` on the path.", _excerpts())
    assert repaired == "`load` calls `read` on the path [cfg.py:11]."
    assert repair_uncited("It is fast and reliable.", _excerpts()) is None


def test_narrow_keeps_the_span_when_nothing_matches() -> None:
    excerpt = _excerpts()[0]
    assert narrow("unrelated words", excerpt, (10, 13)) == (10, 13)


def test_sentence_stream_releases_each_sentence_once_verified(tmp_path: Path) -> None:
    (tmp_path / "cfg.py").write_text("\n" * 9 + "\n".join(SOURCE) + "\n")
    excerpts = _excerpts()
    stream = SentenceStream(excerpts, CitationValidator(tmp_path), [e.span for e in excerpts])
    released = []
    for token in ["`load` reads the ", "file first [C1:10-11]", ". It then ", "logs a warning."]:
        released += stream.feed(token)
    assert released == ["`load` reads the file first [cfg.py:10-11]."]
    assert stream.finish() == []  # the second sentence has no evidence anywhere
    assert [d.reason for d in stream.dropped] == ["no citation"]
    assert stream.answer == "`load` reads the file first [cfg.py:10-11]."


def test_sentence_stream_recognises_not_found(tmp_path: Path) -> None:
    stream = SentenceStream(_excerpts(), CitationValidator(tmp_path), [])
    stream.feed("NOT_FOUND_IN_CODEBASE\nLook for: `retry_policy`, Backoff, cfg.toml, extra")
    assert stream.finish() == []
    assert stream.is_not_found
    assert stream.look_for == ["retry_policy", "Backoff", "cfg.toml"]


def test_names_to_look_for_can_be_listed_one_per_line(tmp_path: Path) -> None:
    stream = SentenceStream(_excerpts(), CitationValidator(tmp_path), [])
    stream.feed("NOT_FOUND_IN_CODEBASE\nLook for:\n- `load_app`\n2. ScriptInfo\n* cli.py")
    assert stream.finish() == []
    assert stream.look_for == ["load_app", "ScriptInfo", "cli.py"]


def test_a_rewritten_not_found_marker_is_not_taken_for_an_answer(tmp_path: Path) -> None:
    (tmp_path / "cfg.py").write_text("\n" * 9 + "\n".join(SOURCE) + "\n")
    excerpts = _excerpts()
    stream = SentenceStream(excerpts, CitationValidator(tmp_path), [e.span for e in excerpts])
    # Seen with Gemini: the marker in words, with citations on it and on the names.
    stream.feed("Not found in codebase [C1:10-11]. Look for: `load`, `Backoff` [C1:10, C1:11].")
    assert stream.finish() == []
    assert stream.is_not_found and not stream.kept
    assert stream.look_for == ["load", "Backoff"]


def test_sentences_naming_code_that_was_never_shown_are_dropped(tmp_path: Path) -> None:
    (tmp_path / "cfg.py").write_text("\n" * 9 + "\n".join(SOURCE) + "\n")
    excerpts = _excerpts()
    stream = SentenceStream(excerpts, CitationValidator(tmp_path), [e.span for e in excerpts])
    stream.feed("`load` caches results with `lru_cache_store` [C1:10-13]. ")
    stream.feed("`load` calls `read` [C1:11].")
    assert stream.finish() == ["`load` calls `read` [cfg.py:11]."]
    assert "lru_cache_store" in stream.dropped[0].reason


def test_names_from_the_shown_file_paths_are_not_invented(tmp_path: Path) -> None:
    (tmp_path / "test_pprint.py").write_text("\n" * 9 + "\n".join(SOURCE) + "\n")
    load = ContextExcerpt("test_pprint.py", 10, 13, "load", "function", "python", tuple(SOURCE[:4]))
    stream = SentenceStream([load], CitationValidator(tmp_path), [load.span])
    stream.feed("`load` is defined in `test_pprint.py` [C1:10-13].")
    assert stream.finish() == ["`load` is defined in `test_pprint.py` [test_pprint.py:10-13]."]


def test_invisible_code_markers_become_backticks() -> None:
    raw = "The ⁠ validate ⁠ method reads​ the file."
    assert SentenceStream._clean(raw) == "The `validate` method reads the file."


def test_a_not_shown_note_follows_the_claims_without_a_citation(tmp_path: Path) -> None:
    (tmp_path / "cfg.py").write_text("\n" * 9 + "\n".join(SOURCE) + "\n")
    excerpts = _excerpts()
    stream = SentenceStream(excerpts, CitationValidator(tmp_path), [e.span for e in excerpts])
    released = stream.feed("**Not shown:** where the file is cached [C1:10] [cache.md]. ")
    released += stream.feed("`load` reads the file first [C1:10-11]. ")
    released += stream.finish()
    note = "Not shown: where the file is cached."
    assert released == ["`load` reads the file first [cfg.py:10-11].", note]
    assert stream.answer == f"`load` reads the file first [cfg.py:10-11]. {note}"
    assert not stream.dropped and stream.stats.gaps == 1


def test_only_notes_about_the_question_are_kept(tmp_path: Path) -> None:
    (tmp_path / "cfg.py").write_text("\n" * 9 + "\n".join(SOURCE) + "\n")
    excerpts = _excerpts()
    spans = [e.span for e in excerpts]
    question = "How does load read the config file, and where is it cached?"
    stream = SentenceStream(excerpts, CitationValidator(tmp_path), spans, question=question)
    stream.feed("`load` reads the file first [C1:10-11]. ")
    stream.feed("Not shown: the exact implementation details of `parse_flags`. ")
    stream.feed("Not shown: where the file is cached.")
    assert stream.finish()[-1] == "Not shown: where the file is cached."
    assert stream.gaps == ["Not shown: where the file is cached."]
    assert [d.reason for d in stream.dropped] == ["names nothing the question asked"]


def test_a_reply_that_is_only_a_note_means_not_found(tmp_path: Path) -> None:
    stream = SentenceStream(_excerpts(), CitationValidator(tmp_path), [])
    stream.feed("Not shown: how the retry delay is chosen.")
    assert stream.finish() == []
    assert stream.only_gaps and not stream.kept
    assert stream.missing == "how the retry delay is chosen"


def test_notes_are_not_claims() -> None:
    from glowfin.generation.validator import split_answer

    [note] = split_answer("Not shown: how the cache is invalidated when a file changes.")
    assert note.is_gap and not note.is_claim


def test_stream_keeps_short_and_multilingual_cited_answers(tmp_path: Path) -> None:
    lines = ("def handle_route():", "    return resolve()")
    (tmp_path / "router.py").write_text("\n".join(lines), encoding="utf-8")
    excerpt = ContextExcerpt("router.py", 1, 2, "handle_route", "function", "python", lines)
    for answer in (
        "Функция `handle_route` возвращает результат вызова `resolve` [C1:1-2].",
        "返回结果 [C1:2]。",
        "返します [C1:2]。",
        "परिणाम लौटाता है [C1:2]।",
        "تعيد النتيجة [C1:2].",
        "Port 8000 [C1:2].",
        "30 seconds [C1:2].",
    ):
        stream = SentenceStream([excerpt], CitationValidator(tmp_path), [excerpt.span])
        assert stream.feed(answer) + stream.finish() == [answer.replace("C1:", "router.py:")]


def test_stream_waits_for_citation_after_unicode_punctuation(tmp_path: Path) -> None:
    (tmp_path / "cfg.py").write_text("\n" * 9 + "\n".join(SOURCE) + "\n")
    excerpts = _excerpts()
    stream = SentenceStream(excerpts, CitationValidator(tmp_path), [e.span for e in excerpts])
    assert stream.feed("返回结果。[C1:") == []
    assert stream.feed("10]下一句") == ["返回结果。 [cfg.py:10]"]
    assert repair_uncited("`load` 返回结果。", excerpts[:1]) == "`load` 返回结果 [cfg.py:10]。"


def test_partial_citation_holds_only_the_sentence_it_can_support(tmp_path: Path) -> None:
    (tmp_path / "cfg.py").write_text("\n" * 9 + "\n".join(SOURCE) + "\n")
    excerpts = _excerpts()
    stream = SentenceStream(excerpts, CitationValidator(tmp_path), [e.span for e in excerpts])
    assert stream.feed("第一句。[C1:10]第二句。【C1:") == ["第一句。 [cfg.py:10]"]
    assert stream.feed("11】") == []
    assert stream.finish() == ["第二句。 [cfg.py:11]"]


def test_stream_detects_identifier_next_to_chinese(tmp_path: Path) -> None:
    (tmp_path / "cfg.py").write_text("\n" * 13)
    excerpts = _excerpts()
    stream = SentenceStream(excerpts, CitationValidator(tmp_path), [e.span for e in excerpts])
    stream.feed("使用made_up_name返回结果 [C1:10]。")
    assert not stream.finish()
    assert "made_up_name" in stream.dropped[0].reason


def test_fullwidth_gap_prefix(tmp_path: Path) -> None:
    stream = SentenceStream(_excerpts(), CitationValidator(tmp_path), [])
    stream.feed("Not shown：缓存位置。")
    stream.finish()
    assert stream.gaps == ["Not shown:缓存位置。"]


def test_stream_keeps_citation_after_bold_closer(tmp_path: Path) -> None:
    (tmp_path / "cfg.py").write_text("\n" * 13)
    excerpts = _excerpts()
    stream = SentenceStream(excerpts, CitationValidator(tmp_path), [e.span for e in excerpts])
    released = []
    for char in "**默认端口是八千。** [C1:10]":
        released.extend(stream.feed(char))
    assert released + stream.finish() == ["**默认端口是八千。** [cfg.py:10]"]


def test_mixed_script_identifiers_are_not_truncated() -> None:
    from glowfin.generation.identifiers import identifiers

    assert identifiers("café_name naïveFoo straße_id привет_world foo_baré") == set()
    assert identifiers("使用made_up_name返回结果") == {"made_up_name"}


def test_identifier_boundaries_with_korean_and_japanese() -> None:
    from glowfin.generation.identifiers import identifiers

    assert identifiers("made_up_name을 호출하고 결과를 반환합니다 [C1:3].") == {"made_up_name"}
    assert identifiers("ユーザーmade_up_name") == {"made_up_name"}
    assert not identifiers("café_name α_name привет_world cafe\u0301_name ａ_name")


def test_stream_keeps_swedish_quote_across_tokens(tmp_path: Path) -> None:
    lines = ("def load():", "    read()", "    retry()")
    (tmp_path / "reader.py").write_text("\n".join(lines), encoding="utf-8")
    excerpt = ContextExcerpt("reader.py", 1, 3, "load", "function", "python", lines)
    stream = SentenceStream([excerpt], CitationValidator(tmp_path), [excerpt.span])
    answer = "Den visar »Filen saknas. Försök igen» [C1:3]. Den läser filen [C1:2]."
    released = []
    for char in answer:
        released.extend(stream.feed(char))
    assert released + stream.finish() == [
        "Den visar »Filen saknas. Försök igen» [reader.py:3].",
        "Den läser filen [reader.py:2].",
    ]
    assert not stream.dropped
