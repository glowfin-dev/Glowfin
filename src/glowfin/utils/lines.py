"""Split file text into lines the way editors, Git and GitHub count them."""

from __future__ import annotations


def split_lines(text: str, *, keepends: bool = False) -> list[str]:
    """The lines of ``text``, splitting only at ``\\n``.

    A ``\\r`` before the ``\\n`` is dropped (kept in the line ending when ``keepends`` is
    true), and other characters such as form feeds stay inside their line. Like
    ``str.splitlines()``, a trailing newline does not add an empty line at the end.
    """
    if not text:
        return []
    parts = text.split("\n")
    trailing_newline = parts[-1] == ""
    if trailing_newline:
        parts.pop()
    if keepends:
        lines = [part + "\n" for part in parts]
        if not trailing_newline:
            lines[-1] = parts[-1]
        return lines
    return [part[:-1] if part.endswith("\r") else part for part in parts]
