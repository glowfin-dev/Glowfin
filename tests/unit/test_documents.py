"""Unit tests for splitting docs, configuration and build files into sections."""

from __future__ import annotations

import json

from glowfin.ingestion.documents import category, parse_document


def _sections(content: str, language: str) -> list[tuple[str, int, int]]:
    parsed = parse_document("f", content, language)
    return [(d.qualified_name, d.start_line, d.end_line) for d in parsed.walk()]


def test_markdown_sections_follow_headings_but_not_fenced_code() -> None:
    content = (
        "Intro line\n"
        "# Install\n"
        "pip install x\n"
        "```bash\n"
        "# not a heading\n"
        "```\n"
        "## With Docker\n"
        "docker compose up\n"
    )
    assert _sections(content, "markdown") == [
        ("", 1, 1),
        ("Install", 2, 6),
        ("Install > With Docker", 7, 8),
    ]


def test_toml_tables() -> None:
    content = '[project]\nname = "x"\n\n[tool.ruff]\nline-length = 99\n'
    assert _sections(content, "toml") == [("project", 1, 2), ("tool.ruff", 4, 5)]


def test_yaml_top_level_keys_hold_second_level_keys() -> None:
    content = "name: CI\non: push\njobs:\n  lint:\n    runs-on: x\n  test:\n    runs-on: y\n"
    assert _sections(content, "yaml") == [
        ("name", 1, 1),
        ("on", 2, 2),
        ("jobs", 3, 7),
        ("jobs.lint", 4, 5),
        ("jobs.test", 6, 7),
    ]


def test_makefile_targets_and_dockerfile_stages() -> None:
    make = "# helpers\ntest:\n\tpytest\n\nlint: deps\n\truff check\n"
    assert _sections(make, "make") == [("", 1, 1), ("test", 2, 3), ("lint", 5, 6)]
    docker = "ARG V=1\nFROM python:3.12 AS build\nRUN make\nFROM debian\nCOPY . .\n"
    assert _sections(docker, "dockerfile") == [
        ("stage build", 1, 3),
        ("stage debian", 4, 5),
    ]


def test_notebook_cells_keep_their_lines_in_the_json_file() -> None:
    notebook = {
        "cells": [
            {"cell_type": "markdown", "source": ["# Title\n"], "metadata": {}},
            {
                "cell_type": "code",
                "source": ["x = load()\n", "print(x)\n"],
                "outputs": [{"text": ["huge output"]}],
                "metadata": {},
            },
        ],
        "metadata": {},
        "nbformat": 4,
    }
    content = json.dumps(notebook, indent=1)
    lines = content.splitlines()
    parsed = parse_document("nb.ipynb", content, "notebook")
    assert not parsed.index_gaps
    cell = parsed.definitions[-1]
    assert [lines[i - 1].strip() for i in range(cell.start_line, cell.end_line + 1)] == [
        '"x = load()\\n",',
        '"print(x)\\n"',
    ]


def test_categories() -> None:
    assert category("markdown") == "docs"
    assert category("yaml") == "config"
    assert category("python") == "code"
    assert category("sql") == "code"


def test_rst_underline_and_overline_headings() -> None:
    content = "Title\n=====\nbody\n"
    assert _sections(content, "rst") == [("Title", 1, 3)]
    content = "=====\nTitle\n=====\nbody\n"
    assert _sections(content, "rst") == [("Title", 1, 4)]
    content = "intro\n\nTitle\n=====\nbody\n"
    assert _sections(content, "rst") == [("", 1, 1), ("Title", 3, 5)]


def test_rst_heading_on_the_first_line_is_not_dropped() -> None:
    # Regression: the placeholder head at line 1 used to swallow a heading starting there.
    content = "Title\n=====\nbody\n"
    assert _sections(content, "rst")[0][0] == "Title"


def test_sql_objects() -> None:
    content = "CREATE TABLE users (id int);\nCREATE VIEW v AS SELECT 1;\n"
    assert _sections(content, "sql") == [("users", 1, 1), ("v", 2, 2)]


def test_json_sections() -> None:
    content = '{\n  "name": "x",\n  "jobs": {\n    "lint": 1\n  }\n}\n'
    assert _sections(content, "json") == [
        ("", 1, 1),
        ("name", 2, 2),
        ("jobs", 3, 6),
        ("jobs.lint", 4, 6),
    ]


def test_yaml_and_json_without_keys_fall_back_to_blocks() -> None:
    assert _sections("just text\n", "yaml") == []
    assert _sections("42\n", "json") == []


def test_yaml_and_json_leading_content_inserts_blank_section() -> None:
    assert _sections("# c\nname: x\n", "yaml") == [("", 1, 1), ("name", 2, 2)]
    assert _sections('// c\n{\n  "name": "x"\n}\n', "json") == [("", 1, 2), ("name", 3, 4)]


def test_makefile_target_on_first_line() -> None:
    content = "test:\n\tpytest\n"
    assert _sections(content, "make") == [("test", 1, 2)]


def test_notebook_rejects_invalid_json_and_missing_cells() -> None:
    parsed = parse_document("f", "{bad json", "notebook")
    assert parsed.definitions == []
    parsed = parse_document("f", '{"cells": "x"}', "notebook")
    assert parsed.definitions == []


def test_notebook_skips_empty_sources() -> None:
    import json

    notebook = {
        "cells": [
            {"cell_type": "code", "source": []},
            {"cell_type": "code", "source": ["x = 1\n"]},
        ]
    }
    content = json.dumps(notebook, indent=1)
    parsed = parse_document("f", content, "notebook")
    assert [d.qualified_name for d in parsed.walk()] == ["cell 2"]


def test_notebook_string_source() -> None:
    import json

    notebook = {"cells": [{"cell_type": "code", "source": "x = 1\n"}]}
    content = json.dumps(notebook, indent=1)
    parsed = parse_document("f", content, "notebook")
    assert [d.qualified_name for d in parsed.walk()] == ["cell 1"]


def test_notebook_breaks_when_source_runs_off_the_end() -> None:
    # A cell that claims a source but the file has no matching field: parsing stops.
    import json

    notebook = {"cells": [{"cell_type": "code", "source": ["x = 1\n"]}]}
    content = json.dumps(notebook)
    # Drop the closing of the source array so the cursor never finds a terminator? Instead
    # truncate the content so the source field is missing entirely.
    content = content.replace('"source"', '"nope"')
    parsed = parse_document("f", content, "notebook")
    assert parsed.definitions == []


def test_notebook_stops_when_source_field_missing_from_lines() -> None:
    import json

    from glowfin.ingestion.documents import _notebook_cells

    notebook = {"cells": [{"cell_type": "code", "source": ["x = 1\n"]}]}
    content = json.dumps(notebook, indent=1)
    lines = [ln for ln in content.splitlines() if '"source"' not in ln]
    assert _notebook_cells(content, lines) == []


def test_notebook_cursor_advances_past_empty_source() -> None:
    # Two cells: first has an empty source, second has code. The second must still be found.
    import json

    notebook = {
        "cells": [
            {"cell_type": "code", "source": []},
            {"cell_type": "code", "source": ["y = 2\n"]},
        ]
    }
    content = json.dumps(notebook, indent=1)
    parsed = parse_document("f", content, "notebook")
    assert [d.qualified_name for d in parsed.walk()] == ["cell 2"]


def test_rst_duplicate_heading_is_skipped() -> None:
    # Three underline-only lines: the second detection lands on the same start line.
    assert _sections("=====\n=====\n=====\n", "rst") == [("=====", 1, 3)]


def test_notebook_empty_source_array_still_advances_cursor() -> None:
    from glowfin.ingestion.documents import _notebook_cells

    content = (
        '{\n "cells": [\n  {\n   "cell_type": "code",\n   "source": [\n\n   ]\n  },\n'
        '  {\n   "cell_type": "code",\n   "source": [\n    "x = 1\\n"\n   ]\n  }\n ]\n}\n'
    )
    lines = content.splitlines()
    cells = _notebook_cells(content, lines)
    assert [c.name for c in cells] == ["cell 2"]


def test_notebook_single_line_with_leading_empty_cell_keeps_later_cells() -> None:
    # A notebook saved on one line that starts with an empty cell must not lose the rest.
    import json

    from glowfin.ingestion.documents import _notebook_cells

    notebook = {
        "cells": [
            {"cell_type": "code", "source": []},
            {"cell_type": "code", "source": ["x = 1\n"]},
        ]
    }
    content = json.dumps(notebook)
    lines = content.splitlines()
    cells = _notebook_cells(content, lines)
    assert [c.name for c in cells] == ["cell 2"]


def test_notebook_empty_source_without_source_line_breaks() -> None:
    from glowfin.ingestion.documents import _notebook_cells

    content = '{"cells": [{"cell_type": "code", "source": []}]}'
    lines = [ln for ln in content.splitlines() if '"source"' not in ln]
    assert _notebook_cells(content, lines) == []


def test_pubspec_yaml_sets_name_signature() -> None:
    content = "name: glowfin\nversion: 1.0\n"
    parsed = parse_document("pubspec.yaml", content, "yaml")
    name_section = next(d for d in parsed.walk() if d.name == "name")
    assert name_section.signature == "name: glowfin"


def test_pubspec_yaml_invalid_yaml_is_ignored() -> None:
    content = "name: [unterminated\n"
    parsed = parse_document("pubspec.yaml", content, "yaml")
    assert parsed.definitions  # still parsed as yaml sections


def test_form_feed_inside_a_line_does_not_shift_sections() -> None:
    content = "Intro\x0cstill intro\n# Install\npip install x\n"
    assert _sections(content, "markdown") == [("", 1, 1), ("Install", 2, 3)]
