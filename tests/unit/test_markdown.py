"""Text from others in what is posted on GitHub: no links, no notifications, code unchanged.

Each case was a live link, image, formula or mention when GitHub rendered it as it is, or could
break out of a code block.
"""

from __future__ import annotations

import re

import pytest

from glowfin.utils.markdown import code, inert, without_mentions

URL = "https://site.example/x"
TAG = f'<a href="{URL}">x</a>'

HOSTILE = [
    TAG,
    f"[click][1]\n\n[1]: {URL}",
    f"[a [b] c]({URL})",
    f"![x]({URL}.png)",
    f"<{URL}>",
    f"go to {URL} now, or HTTPS://site.example, ftp://site.example, www.site.example",
    "https:\\//site.example/x",
    "_@octocat_ @octocat \\@octocat &#64;octocat someone@site.example",
    "see #1, octocat/Hello-World#1 and GH-1",
    f"$`{TAG}`$ and $$\\href{{{URL}}}{{x}}$$",
    f"[^1]\n\n[^1]: {URL}",
    # Backticks that GitHub pairs differently than they look.
    f"`a\n\n{TAG}`",
    f"`a\r\r{TAG}`",
    f"\\`{TAG}`",
    f"\\\\`{TAG}\\`",
    f"``a`{TAG}``b`",
    f"`` ` `` {TAG} `` ` ``",
    # A table splits its cells before it looks for code.
    f"a | b\n---|---\n`a | {TAG} | b`",
    # Blocks that end early.
    f"~~~ a`b\n```py\n~~~\n{TAG}\n```",
    f"- x\n  ```py\n  a\n{TAG}\n  ```",
    f"```\n````\n{TAG}\n```",
    f"``` `x`\n{TAG}",
    f"<pre>\n`{TAG}`\n</pre>",
    # Blocks that GitHub draws, with links in them.
    f'```mermaid\ngraph TD\nclick A href "{URL}"\n```',
    f"```math\n\\href{{{URL}}}{{x}}\n```",
]


_ESCAPE_OR_CODE = r"\\[!-/:-@\[-`{-~]|(`+)(?!`).*?(?<!`)\1(?!`)"


def outside_code(markdown: str) -> str:
    """The Markdown without its code and escaped characters: what GitHub could act on."""
    out: list[str] = []
    fence = ""
    for line in markdown.split("\n"):
        if fence:
            fence = "" if line == fence else fence
        elif opened := re.fullmatch(r"(`{3,})(\w*)", line):
            assert opened.group(2) not in ("mermaid", "math")
            fence = opened.group(1)
        else:
            out.append(re.sub(_ESCAPE_OR_CODE, lambda m: "CODE" if m[1] else "", line))
    assert not fence
    return "\n".join(out)


@pytest.mark.parametrize("text", HOSTILE)
def test_text_from_others_cannot_link_or_notify(text: str) -> None:
    shown = outside_code(inert(text)).replace("<span>$</span>", "")
    assert not re.search(r"[<\[\]|~$`]|://|www\.|@(?!\u200b)|#\d|&(?!amp;|lt;)", shown), shown


@pytest.mark.parametrize("text", HOSTILE)
def test_a_name_from_others_stays_one_piece_of_code(text: str) -> None:
    assert outside_code(f"x {code(text)} y") == "x CODE y"


@pytest.mark.parametrize(
    "text",
    [
        "The `@app.route` decorator calls `handlers[name](event)`, and **sets** it.",
        "- one\n- `List<int>` and `a|b`\n\n1. two",
        '```py\nx = d[k](1)  # @me\n\n<a href="x">\n```',
        "## Heading\n\nIt's _here_ (see below): 100% done, a > b.",
    ],
)
def test_code_and_formatting_are_kept(text: str) -> None:
    assert inert(text) == text


def test_an_indented_or_open_block_becomes_a_plain_one() -> None:
    assert inert("- run:\n  ~~~sh\n  make\n    all\n  ~~~\n- then") == (
        "- run:\n```sh\nmake\n  all\n```\n- then"
    )
    assert inert("```py\nx = 1") == "```py\nx = 1\n```"


def test_only_citations_become_links() -> None:
    def link(path: str, start: int, end: int) -> str | None:
        return f"https://code.example/{path}#{start}-{end}" if path == "a.py" else None

    assert inert("It does [a.py:1-2] [b.py:3] `[a.py:4]`.", link) == (
        "It does [a.py:1-2](https://code.example/a.py#1-2) \\[b.py:3\\] `[a.py:4]`."
    )


def test_long_names_are_cut() -> None:
    assert len(code("x" * 5000)) == 302 and code("a\nb") == "`a b`" and code(" ") == ""


def test_our_own_markdown_keeps_its_links() -> None:
    text = "[`f`](https://github.com/o/r/blob/a/b.py#L1) for @octocat, _@me_ and `@decorator`"
    assert without_mentions(text) == (
        "[`f`](https://github.com/o/r/blob/a/b.py#L1) for @\u200boctocat, _@\u200bme_ and "
        "`@decorator`"
    )
