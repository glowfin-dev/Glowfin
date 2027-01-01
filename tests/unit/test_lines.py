"""Tests for splitting file text into lines only at newlines."""

from __future__ import annotations

from glowfin.utils.lines import split_lines


def test_split_lines_ignores_form_feeds_and_has_no_extra_final_line() -> None:
    assert split_lines("a\x0cb\nc\r\n") == ["a\x0cb", "c"]
    assert split_lines("a\rb\n") == ["a\rb"]
    assert split_lines("a\n\n") == ["a", ""]
    assert split_lines("") == []
    assert split_lines("\x0c") == ["\x0c"]


def test_split_lines_keeps_line_endings_when_asked() -> None:
    assert split_lines("a\r\nb\n", keepends=True) == ["a\r\n", "b\n"]
    assert split_lines("a\r\nb", keepends=True) == ["a\r\n", "b"]
    assert split_lines("", keepends=True) == []
