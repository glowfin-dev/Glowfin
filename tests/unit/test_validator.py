"""Unit tests for citation parsing and validation."""

from __future__ import annotations

from pathlib import Path

import pytest

from glowfin.generation.validator import (
    Citation,
    CitationValidator,
    drop_uncited,
    parse_citations,
    split_answer,
)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    (tmp_path / "router.py").write_text(
        "\n".join(f"line {i}" for i in range(1, 11)) + "\n", encoding="utf-8"
    )
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "auth.py").write_text(
        "def hash_password(pw):\n    return pw[::-1]\n", encoding="utf-8"
    )
    return tmp_path


# --- parse_citations ----------------------------------------------------------


def test_parse_citations_extracts_ranges_and_single_lines() -> None:
    text = "Routing is handled here [router.py:1-5]. Auth lives there [pkg/auth.py:2]."
    cites = parse_citations(text)
    assert cites == [
        Citation("router.py", 1, 5),
        Citation("pkg/auth.py", 2, 2),
    ]


def test_parse_citations_deduplicates() -> None:
    text = "A [router.py:1-5]. B [router.py:1-5]."
    assert len(parse_citations(text)) == 1


def test_parse_citations_none_when_absent() -> None:
    assert parse_citations("no citations here at all") == []


# --- CitationValidator --------------------------------------------------------


def test_valid_citation_passes(repo: Path) -> None:
    validator = CitationValidator(repo)
    result = validator.validate("Routing is defined here [router.py:1-5].")
    assert result.ok
    assert result.invalid_citations == []
    assert result.checks[0].exists


def test_out_of_range_line_is_caught(repo: Path) -> None:
    # router.py has 10 lines; line 999 must be rejected (the definition-of-done case).
    validator = CitationValidator(repo)
    result = validator.validate("This is wrong [router.py:999].")
    assert not result.ok
    assert Citation("router.py", 999, 999) in result.invalid_citations
    assert "outside" in result.checks[0].reason


def test_end_past_eof_is_caught(repo: Path) -> None:
    validator = CitationValidator(repo)
    result = validator.validate("Spills over [router.py:8-50].")
    assert not result.ok
    assert result.checks[0].exists is False


def test_missing_file_is_caught(repo: Path) -> None:
    validator = CitationValidator(repo)
    result = validator.validate("Ghost file [does_not_exist.py:1-2].")
    assert not result.ok
    assert result.checks[0].reason == "file not found"


def test_inverted_range_is_caught(repo: Path) -> None:
    validator = CitationValidator(repo)
    result = validator.validate("Backwards [router.py:5-2].")
    assert not result.ok


def test_no_citations_rejected(repo: Path) -> None:
    validator = CitationValidator(repo)
    result = validator.validate("An answer with no citations whatsoever.")
    assert not result.ok
    assert "no citations" in result.reason.lower()


def test_similarity_reflects_overlap(repo: Path) -> None:
    validator = CitationValidator(repo)
    result = validator.validate(
        "The hash_password function reverses the pw value [pkg/auth.py:1-2]."
    )
    assert result.ok
    # Sentence shares identifiers (hash_password, pw) with the cited code → non-zero similarity.
    assert result.checks[0].similarity > 0.0


def test_mixed_valid_and_invalid(repo: Path) -> None:
    validator = CitationValidator(repo)
    result = validator.validate("Good [router.py:1-3]. Bad [router.py:900-905].")
    assert not result.ok
    assert len(result.invalid_citations) == 1
    assert result.invalid_citations[0].start == 900


# --- sentence splitting and per-sentence rules -----------------------------------


def test_split_answer_attaches_trailing_citation_to_previous_sentence() -> None:
    sentences = split_answer(
        "Routing is handled here. [router.py:1-2] It returns early [router.py:3]."
    )
    assert [s.text for s in sentences] == ["Routing is handled here.", "It returns early."]
    assert [len(s.citations) for s in sentences] == [1, 1]


def test_split_answer_ignores_code_blocks_and_headings() -> None:
    answer = "## How it works\n```python\nx = a.b()\n```\nThe value is cached [router.py:1]."
    sentences = split_answer(answer)
    assert [s.text for s in sentences] == ["The value is cached."]


def test_uncited_sentence_fails_validation(repo: Path) -> None:
    answer = "The router reads line one [router.py:1-2]. It also does something else entirely."
    result = CitationValidator(repo).validate(answer)
    assert not result.ok
    assert result.only_uncited
    assert result.uncited_sentences == ["It also does something else entirely."]
    assert "no citation" in result.feedback()


def test_short_fragments_do_not_need_citations(repo: Path) -> None:
    answer = "In short: [router.py:1] The router reads line one [router.py:1-2]."
    assert CitationValidator(repo).validate(answer).ok


def test_citation_outside_shown_excerpts_fails(repo: Path) -> None:
    answer = "The router reads its last lines [router.py:8-10]."
    result = CitationValidator(repo).validate(answer, allowed_spans=[("router.py", 1, 5)])
    assert not result.ok
    assert result.out_of_context == [Citation("router.py", 8, 10)]
    assert CitationValidator(repo).validate(answer, allowed_spans=[("router.py", 1, 10)]).ok


def test_path_traversal_citation_is_not_read(repo: Path, tmp_path: Path) -> None:
    (tmp_path.parent / "secret.txt").write_text("top secret\n", encoding="utf-8")
    answer = "The secret is stored outside [../secret.txt:1]."
    result = CitationValidator(repo).validate(answer)
    assert not result.ok
    assert result.invalid_citations == [Citation("../secret.txt", 1, 1)]


def test_drop_uncited_keeps_cited_sentences() -> None:
    answer = "The router reads line one [router.py:1-2]. It also does something else entirely."
    trimmed = drop_uncited(answer, ["It also does something else entirely."])
    assert trimmed == "The router reads line one [router.py:1-2]."


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Seen here【src/a.py:45-46】.", "Seen here[src/a.py:45-46]."),
        ("Seen here [src/a.py:45‑46].", "Seen here [src/a.py:45-46]."),
        ("Seen here [src/a.py:45 – 46].", "Seen here [src/a.py:45-46]."),
        ("Seen here [src/a.py:L10-L12].", "Seen here [src/a.py:10-12]."),
        ("Both [a.py:1-2, b.py:9].", "Both [a.py:1-2] [b.py:9]."),
        ("A `list[str]` and [not a citation].", "A `list[str]` and [not a citation]."),
        ("Bare lines【26-47】stay as they are.", "Bare lines【26-47】stay as they are."),
    ],
)
def test_normalize_citations(raw: str, expected: str) -> None:
    from glowfin.generation.validator import normalize_citations

    assert normalize_citations(raw) == expected


def test_full_stop_inside_a_quote_does_not_end_the_sentence() -> None:
    answer = (
        'It returns "The model is rate-limited right now. Please wait." and the type '
        "`rate_limited` [router.py:1-2]."
    )
    sentences = split_answer(answer)
    assert len(sentences) == 1
    assert sentences[0].citations


def test_only_trailing_uncited_sentences_are_droppable(repo: Path) -> None:
    trailing = "The router reads line one [router.py:1-2]. Overall this design is robust."
    leading = "That marker matters a great deal. When present, routing stops [router.py:1-2]."
    assert CitationValidator(repo).validate(trailing).droppable
    result = CitationValidator(repo).validate(leading)
    assert result.only_uncited and not result.droppable


@pytest.mark.parametrize(
    "text", ["Это простой ответ", "返回结果", "値を返す", "यह सही है", "هذه جملة مفيدة"]
)
def test_uncited_multilingual_claims(text: str) -> None:
    assert split_answer(text)[0].is_claim


@pytest.mark.parametrize(
    "text",
    ["फ़ंक्शन", "مُحَمَّد", "要約：[router.py:1]", "。[router.py:1]", "Not shown: cache [router.py:1]"],
)
def test_fragments_remain_nonclaims(text: str) -> None:
    assert not split_answer(text)[0].is_claim


@pytest.mark.parametrize("end", ["。", "！", "？", "！？", "。!？", "！?！", "।", "॥", "؟"])
def test_sentence_boundaries_without_spaces(end: str) -> None:
    first, second = split_answer(f"第一句{end}[router.py:1]第二句 [router.py:2]。")
    assert first.text == f"第一句{end}"
    assert first.citations == (Citation("router.py", 1, 1),)
    assert second.text == "第二句。"
    assert second.citations == (Citation("router.py", 2, 2),)


def test_cjk_punctuation_in_quotes_and_code() -> None:
    assert len(split_answer("「本当？」と `a。b` を返す [router.py:1]。")) == 1


@pytest.mark.parametrize("separator", ["،", "؛"])
def test_arabic_separator_after_citation(separator: str) -> None:
    first, second = split_answer(f"هل هذا صحيح؟[router.py:1]{separator} نعم [router.py:2].")
    assert first.text == f"هل هذا صحيح؟{separator}"
    assert second.text == "نعم."


@pytest.mark.parametrize(
    "quoted",
    ["文字 `「` を返す [router.py:1]。", "Функция „handle“ возвращает значение [router.py:1]. "],
)
def test_quote_does_not_hide_uncited_following_claim(repo: Path, quoted: str) -> None:
    result = CitationValidator(repo).validate(quoted + "次の文は根拠なし。")
    assert not result.ok
    assert result.uncited_sentences == ["次の文は根拠なし。"]


@pytest.mark.parametrize("word", ["and", "or", "See also", "also"])
def test_cited_connectors_are_not_claims(word: str) -> None:
    first, tail = split_answer(f"The function returns the text. [C1:1], [C1:2] {word} [C1:3].")
    assert first.is_claim
    assert not tail.is_claim


@pytest.mark.parametrize("quoted", ["„load”", "»load«", "„load“", "«load»"])
def test_quote_styles_do_not_hide_uncited_claims(quoted: str) -> None:
    first, second = split_answer(
        f"Funkcja {quoted} zwraca wynik [C1:2]. Potem serwer usuwa wszystkie pliki."
    )
    assert first.citations
    assert second.is_claim and not second.citations


@pytest.mark.parametrize(
    "text", ["**默认端口是八千。**", "「完了。」", "結果（完了。）", "یہ درست ہے۔", "完了｡"]
)
def test_closing_marks_stay_with_cited_sentence(text: str) -> None:
    first, second = split_answer(f"{text} [C1:2]次の文は根拠なし。")
    assert first.is_claim and first.citations
    assert second.is_claim and not second.citations


def test_fullwidth_parentheses_protect_internal_punctuation() -> None:
    assert len(split_answer("結果（例。補足）を返す [C1:2]。")) == 1


@pytest.mark.parametrize("quoted", ['"[C1:2]"', "“[C1:2]”", "«[C1:2]»", "»[C1:2]«"])
def test_opening_quote_does_not_hide_uncited_sentence(quoted: str) -> None:
    first, second = split_answer(f"第一句。{quoted}第二句。")
    assert not first.citations and second.citations


@pytest.mark.parametrize(
    "text",
    [
        "Click File » Open. Next sentence.",
        "結果（完了。）次の文は根拠なし。",
        "Funkcja „load.” [C1:2] Potem usuwa pliki.",
        "**Default port is 8000.** [C1:2] Next sentence.",
    ],
)
def test_delimiters_do_not_hide_next_sentence(text: str) -> None:
    assert len(split_answer(text)) == 2


@pytest.mark.parametrize("marker", ["*", "**", "***"])
def test_emphasis_closes_before_next_line_citation(marker: str) -> None:
    first, second = split_answer(f"{marker}默认端口是八千。{marker}\n[C1:2]次の文は根拠なし。")
    assert first.citations and first.raw.startswith(f"{marker}默认端口是八千。{marker}")
    assert second.is_claim and not second.citations


@pytest.mark.parametrize(
    "text",
    [
        "It matches src/*.* and *.py files [C1:3].",
        "**Note.** [foo] is used [C1:3].",
        "**It returns the text.** It parses the file [C1:3].",
        "函数（真的吗？）返回文本 [C1:3]。",
        "函数（注意！）返回文本 [C1:3]。",
    ],
)
def test_internal_punctuation_keeps_the_whole_cited_answer(text: str) -> None:
    assert [s.raw for s in split_answer(text)] == [text]


@pytest.mark.parametrize("label", ["»load»", "File»Open", "»File»Open»", "»File » Open»", '„load"'])
def test_quote_variants_keep_uncited_followup_separate(label: str) -> None:
    first, second = split_answer(f"Click {label} here [C1:3]. Then delete every file.")
    assert first.citations
    assert second.is_claim and not second.citations


def test_form_feed_does_not_shift_cited_lines(repo: Path) -> None:
    (repo / "feed.py").write_text("# first\x0cstill first\ndef run():\n    return 1\n")
    validator = CitationValidator(repo)
    assert validator.read_span(Citation("feed.py", 2, 2)) == "def run():"
    assert not validator.validate("See [feed.py:4].").ok
