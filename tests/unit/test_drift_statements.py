"""Tests for reading documentation as statements."""

from __future__ import annotations

from glowfin.drift.statements import code_spans, read_statements

DOC = """\
# Config

Intro sentence one. Second `sentence` here.

- item `alpha_beta` one
- item two

| Key | Default |
|---|---|
| `timeout` | `30` |

```bash
glowfin serve --port 8000
```

```mermaid
graph TD; A-->B
```

<!-- glowfin-ignore -->
Ignored line `gone_name`.

<!-- glowfin-ignore-start -->
Ignored too.
<!-- glowfin-ignore-end -->
Last line.
"""


def test_statements_with_lines_and_kinds() -> None:
    found = [(s.line, s.text) for s in read_statements("README.md", DOC)]
    assert found == [
        (3, "Intro sentence one."),
        (3, "Second `sentence` here."),
        (5, "item `alpha_beta` one"),
        (6, "item two"),
        (10, "| `timeout` | `30` |"),
        (13, "glowfin serve --port 8000"),
        (26, "Last line."),
    ]


def test_table_rows_carry_headers_and_cells() -> None:
    row = next(s for s in read_statements("README.md", DOC) if s.line == 10)
    assert row.context == "Config | columns: Key, Default"
    assert row.columns == ("`timeout`", "`30`")
    assert row.code_spans == ("timeout", "30")
    assert not row.in_code_block


def test_code_block_lines_know_their_language() -> None:
    line = next(s for s in read_statements("README.md", DOC) if s.line == 13)
    assert line.block == "bash" and line.in_code_block
    assert line.context == "Config"


def test_sentences_start_on_their_own_line() -> None:
    text = "First sentence\ncontinues here. Second one\nends.\n"
    found = [(s.line, s.text) for s in read_statements("a.md", text)]
    assert found == [(1, "First sentence continues here."), (2, "Second one ends.")]


def test_headings_nest_and_reset() -> None:
    text = "# A\n\n## B\n\nUnder b.\n\n## C\n\nUnder c.\n"
    contexts = {s.text: s.context for s in read_statements("a.md", text)}
    assert contexts == {"Under b.": "A > B", "Under c.": "A > C"}


def test_ignore_file_marker_skips_everything() -> None:
    assert read_statements("a.md", "<!-- glowfin-ignore-file -->\n\nAnything `x_y`.\n") == []


def test_inline_ignore_marker_skips_only_its_line() -> None:
    text = "Keep this. <!-- glowfin-ignore -->\nAnd this.\n"
    assert [s.text for s in read_statements("a.md", text)] == ["And this."]


def test_markers_written_as_code_are_not_markers() -> None:
    # Docs about the markers show them in inline code and code blocks.
    text = (
        "Add `<!-- glowfin-ignore-file -->` to skip a file.\n\n"
        "```html\n<!-- glowfin-ignore-start -->\n```\n\n"
        "The `run_all` helper starts every job.\n"
    )
    texts = [s.text for s in read_statements("a.md", text)]
    assert "The `run_all` helper starts every job." in texts


def test_a_start_and_end_marker_on_one_line_skip_only_that_line() -> None:
    text = "Skip <!-- glowfin-ignore-start --> me <!-- glowfin-ignore-end -->\nKeep this.\n"
    assert [s.text for s in read_statements("a.md", text)] == ["Keep this."]


def test_restructuredtext_comments_are_markers() -> None:
    text = "Title\n=====\n\n.. glowfin-ignore\n\nSkip this.\n\nKeep this.\n"
    assert [s.text for s in read_statements("a.rst", text)] == ["Keep this."]
    assert read_statements("b.rst", ".. glowfin-ignore-file\n\nAnything.\n") == []


def test_images_and_html_are_not_statements() -> None:
    text = '![logo](logo.png)\n<p align="center">\n<img src="x.png">\n</p>\n\nReal text.\n'
    assert [s.text for s in read_statements("a.md", text)] == ["Real text."]


def test_code_spans() -> None:
    assert code_spans("Run `a b` then ``c`d`` and `e`.") == ("a b", "c`d", "e")


def test_site_generator_markup_is_set_aside() -> None:
    doc = """\
---
title: Configure `old_name`
weight: 10
---
# Setup

{% include note.html %}
{{< alert >}}
Set `timeout` to 30.
{{< /alert >}}

:::tip Faster
Run `tool serve`.
:::

{* ../../docs_src/app.py hl[3] *}
--8<-- "snippets/install.md"

{% highlight ruby %}
Jekyll::Site.new(config)
{% endhighlight %}

{{< highlight go "linenos=table" >}}
cfg := Load()
{{< /highlight >}}
"""
    found = [(s.line, s.text, s.block) for s in read_statements("docs/setup.md", doc)]
    assert found == [
        (9, "Set `timeout` to 30.", None),
        (13, "Run `tool serve`.", None),
        (20, "Jekyll::Site.new(config)", "ruby"),
        (24, "cfg := Load()", "go"),
    ]


def test_mdx_imports_and_components_are_not_prose() -> None:
    doc = """\
import Tabs from '@theme/Tabs';
export const meta = {};

<Tabs>
<TabItem value="py" label="Python">

Call `connect()` first.

</TabItem>
</Tabs>
"""
    assert [s.text for s in read_statements("docs/a.mdx", doc)] == ["Call `connect()` first."]


def test_myst_notes_still_close() -> None:
    doc = ":::{deprecated} 1.2\nUse `old()`.\n:::\n\nUse `new()`.\n"
    assert [s.text for s in read_statements("docs/a.md", doc)] == ["Use `new()`."]


def test_a_sentence_starting_on_a_new_line_has_that_line() -> None:
    doc = "First sentence ends here.\nSecond one starts here and\ngoes on. Third.\n"
    assert [(s.line, s.text) for s in read_statements("a.md", doc)] == [
        (1, "First sentence ends here."),
        (2, "Second one starts here and goes on."),
        (3, "Third."),
    ]


def test_nested_list_items_know_the_item_they_belong_to() -> None:
    doc = """# Scorer

- Returns `{"score": float, "verdict": str}`
  - high: >= 0.75
  - low: >= 0.25

    Explained further here.
- Loads the model
1. Step one
   1. Its first part

A paragraph after the list.
"""
    parents = {s.text: s.parent for s in read_statements("a.md", doc)}
    returns = 'Returns `{"score": float, "verdict": str}`'
    assert parents[returns] == ""
    assert parents["high: >= 0.75"] == returns
    assert parents["low: >= 0.25"] == returns
    assert parents["Explained further here."] == "low: >= 0.25"
    assert parents["Loads the model"] == ""
    assert parents["Its first part"] == "Step one"
    assert parents["A paragraph after the list."] == ""


def test_a_sentence_leaning_on_the_one_before_carries_it() -> None:
    doc = """# Limits

-   `MAX_FORM_PARTS` controls how many fields can be parsed. It is set to 1000 by default.
    Combined with the default `max_form_memory_size`, this means that a form
    will occupy at most 500MB of memory.

The timeout is 30 seconds. Retries are not limited.
"""
    leads = {s.text: s.lead for s in read_statements("a.md", doc)}
    first = "`MAX_FORM_PARTS` controls how many fields can be parsed."
    assert leads[first] == ""
    assert leads["It is set to 1000 by default."] == first
    # It leans on a sentence that leans too: both come with it.
    combined = next(t for t in leads if t.startswith("Combined"))
    assert leads[combined] == f"{first} It is set to 1000 by default."
    assert leads["Retries are not limited."] == ""  # stands on its own


def test_sentences_know_their_paragraph() -> None:
    doc = """By default, every endpoint queries all data. This can cause high load.
With the feature enabled, they apply a default range instead.

A paragraph of one sentence.
"""
    statements = {s.text: s for s in read_statements("a.md", doc)}
    paragraph = statements["This can cause high load."].paragraph
    assert paragraph.startswith("By default") and paragraph.endswith("a default range instead.")
    assert statements["By default, every endpoint queries all data."].paragraph == paragraph
    assert statements["A paragraph of one sentence."].paragraph == ""


def test_a_markdown_hard_line_break_ends_a_sentence() -> None:
    doc = "It refers to the missing third value (so `[2]`).\\\nThe proper fix is to correct the data.\n"
    texts = [s.text for s in read_statements("a.md", doc)]
    assert texts == [
        "It refers to the missing third value (so `[2]`).",
        "The proper fix is to correct the data.",
    ]


def test_form_feed_inside_a_line_does_not_shift_statement_lines() -> None:
    doc = "Intro\x0cstill intro.\nSecond line.\n"
    assert [(s.line, s.text) for s in read_statements("README.md", doc)] == [
        (1, "Intro\x0cstill intro."),
        (2, "Second line."),
    ]
