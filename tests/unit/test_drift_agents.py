"""Tests for drift in the instruction files that coding agents read."""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path

import pytest

from glowfin.config import Config
from glowfin.drift.agents import expand_braces, front_matter_globs, glob_matches_any
from glowfin.drift.docset import Tree
from glowfin.drift.findings import DriftFinding
from glowfin.drift.reporter import DriftReporter
from glowfin.drift.runner import DriftRun, OfflineState, detect_drift
from glowfin.storage.metadata import RepoRecord

INSTRUCTIONS = """\
# Working in this repository

Run `make lint` before every commit.
Run `make test` for the suite.
Call `process_orders()` to handle an order.
The helper lives in `src/app/other.py`.
"""

# Every kind of file that agents read, in the place they read it.
AGENT_FILES = [
    "AGENTS.md",
    "CLAUDE.md",
    "GEMINI.md",
    ".github/copilot-instructions.md",
    ".cursor/rules/style.mdc",
    ".windsurfrules",
    ".windsurf/rules/style.md",
    ".clinerules",
]


def _git(root: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(root), *args],
        check=True,
        capture_output=True,
    )


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def _project(root: Path, agent_files: list[str], text: str = INSTRUCTIONS) -> None:
    """A project whose agent files name a function, a Make target and a file that a later commit
    removes or moves."""
    _write(root, "Makefile", ".PHONY: test lint\ntest:\n\tpytest\nlint:\n\truff check .\n")
    _write(
        root,
        "src/app/legacy.py",
        "def process_orders():\n    return 1\n\ndef keep():\n    return 2\n",
    )
    _write(root, "src/app/other.py", "VALUE = 1\n")
    _write(root, "README.md", "# App\n\nSee the code.\n")
    for rel in agent_files:
        _write(root, rel, text)
    _git(root, "init", "-q", ".")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "one")
    _write(root, "src/app/legacy.py", "def keep():\n    return 2\n")
    _write(root, "Makefile", ".PHONY: test\ntest:\n\tpytest\n")
    _git(root, "mv", "src/app/other.py", "src/app/moved.py")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "two")


def _drift(root: Path) -> DriftRun:
    record = RepoRecord(id="offline", name="repo", source=str(root))
    return asyncio.run(detect_drift(OfflineState(Config(), root), record, llm=None))


def _stale(run: DriftRun, doc_file: str) -> dict[str, DriftFinding]:
    return {
        f.subject or "": f for f in run.findings if f.doc_file == doc_file and f.status == "stale"
    }


@pytest.mark.parametrize(
    "agent_file",
    [
        "GEMINI.md",
        ".github/copilot-instructions.md",
        ".cursor/rules/style.mdc",
        ".windsurfrules",
        ".windsurf/rules/style.md",
    ],
)
def test_a_well_known_file_named_in_an_agent_file_is_checked(
    tmp_path: Path, agent_file: str
) -> None:
    # In a doc for a project's users, `tox.ini` means the reader's own file and is left
    # alone. Agent files are about this repository, so it is checked there.
    _write(tmp_path, "tox.ini", "[tox]\n")
    _write(tmp_path, "README.md", "# App\n\nCopy your `tox.ini` over.\n")
    _write(tmp_path, agent_file, "Run the checks listed in `tox.ini`.\n")
    _git(tmp_path, "init", "-q", ".")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "one")
    _git(tmp_path, "rm", "-q", "tox.ini")
    _git(tmp_path, "commit", "-qm", "two")
    run = _drift(tmp_path)
    assert set(_stale(run, agent_file)) == {"tox.ini"}
    assert _stale(run, "README.md") == {}


@pytest.mark.parametrize("agent_file", AGENT_FILES)
def test_stale_references_are_found_in_every_kind_of_agent_file(
    tmp_path: Path, agent_file: str
) -> None:
    _project(tmp_path, [agent_file])
    run = _drift(tmp_path)
    assert agent_file in run.doc_files
    found = _stale(run, agent_file)
    assert set(found) == {"make lint", "process_orders()", "src/app/other.py"}
    assert all(f.doc_role == "agent" and f.confidence == "high" for f in found.values())
    assert found["src/app/other.py"].suggestion == "src/app/moved.py"


def test_a_name_kept_only_in_agent_files_still_counts_as_removed(tmp_path: Path) -> None:
    # The same stale lines sit in every agent file. If these files counted as code, each would
    # keep the names alive for the others and nothing would be reported.
    _project(tmp_path, AGENT_FILES)
    run = _drift(tmp_path)
    for agent_file in AGENT_FILES:
        assert {"make lint", "process_orders()"} <= set(_stale(run, agent_file)), agent_file


def test_up_to_date_instructions_are_left_alone(tmp_path: Path) -> None:
    _project(tmp_path, ["AGENTS.md"])
    _write(tmp_path, "AGENTS.md", "Run `make test`. Call `keep()`.\nSee `src/app/moved.py`.\n")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "refresh the instructions")
    assert [f for f in _drift(tmp_path).findings if f.status == "stale"] == []


def test_globs_are_read_from_the_front_matter_in_every_form() -> None:
    text = """\
---
description: Style of the API handlers
globs: src/api/**/*.py, tests/api/**
alwaysApply: false
---
globs: not/in/the/front/matter
"""
    assert front_matter_globs(text) == [(3, "src/api/**/*.py"), (3, "tests/api/**")]
    assert front_matter_globs("---\nglobs: *.ts\n---\n") == [(2, "*.ts")]  # not valid YAML
    assert front_matter_globs("---\nglobs: [\"a/*.py\", 'b/*.go']\n---\n") == [
        (2, "a/*.py"),
        (2, "b/*.go"),
    ]
    assert front_matter_globs("---\nglobs:\n  - a/*.py\n  - b/*.go # why\n---\n") == [
        (3, "a/*.py"),
        (4, "b/*.go"),
    ]
    assert front_matter_globs("---\nglobs: src/**/*.{ts,tsx}\n---\n") == [(2, "src/**/*.{ts,tsx}")]
    assert front_matter_globs("---\nglobs:\nalwaysApply: true\n---\n") == []
    assert front_matter_globs("# no front matter\nglobs: *.py\n") == []
    assert front_matter_globs("---\nglobs: *.py\n") == []  # never closed


@pytest.mark.parametrize(
    ("front", "lines"),
    [
        ('applyTo: "a/*.ts,b/*.tsx"', (2, 2)),
        ("applyTo: 'a/*.ts,b/*.tsx'", (2, 2)),
        ("applyTo: a/*.ts, b/*.tsx", (2, 2)),
        ('applyTo: ["a/*.ts", "b/*.tsx"]', (2, 2)),
        ('applyTo:\n  - "a/*.ts"\n  - "b/*.tsx"', (3, 4)),
        ('applyTo:\n- "a/*.ts"\n- "b/*.tsx"', (3, 4)),  # valid YAML without an indent
        ('applyTo: # TypeScript\n- "a/*.ts"\n- "b/*.tsx"', (3, 4)),
    ],
)
def test_apply_to_is_read_as_a_string_or_a_list(front: str, lines: tuple[int, int]) -> None:
    text = f"---\n{front}\nexcludeAgent: code-review\n---\n"
    assert front_matter_globs(text, "applyTo") == [(lines[0], "a/*.ts"), (lines[1], "b/*.tsx")]


@pytest.mark.parametrize(
    ("front", "expected"),
    [
        ("applyTo: >-\n  a/*.ts,\n  b/*.ts", [(3, "a/*.ts"), (4, "b/*.ts")]),
        ("applyTo: |\n  a/*.ts", [(3, "a/*.ts")]),
        ('applyTo: [\n  "a/*.ts",\n  "b/*.ts"\n]', [(3, "a/*.ts"), (4, "b/*.ts")]),
        ('applyTo: ["a/[id]/*.ts", # one\n  "b/*.ts"]', [(2, "a/[id]/*.ts"), (3, "b/*.ts")]),
        ('applyTo:\n  "a/*.ts,b/*.ts"', [(3, "a/*.ts"), (3, "b/*.ts")]),
        ("applyTo:\n  # TypeScript\n  - a/*.ts\n\n  - b/*.ts", [(4, "a/*.ts"), (6, "b/*.ts")]),
        ("applyTo: # nothing yet", []),
    ],
)
def test_a_value_may_go_on_over_later_lines(front: str, expected: list[tuple[int, str]]) -> None:
    text = f"---\n{front}\nexcludeAgent: code-review\n---\n"
    assert front_matter_globs(text, "applyTo") == expected


def test_a_byte_order_mark_before_the_front_matter_is_ignored() -> None:
    assert front_matter_globs("\ufeff---\nglobs: a/*\n---\n") == [(2, "a/*")]


def test_only_the_asked_for_key_is_read() -> None:
    text = "---\nglobs: a/*\napplyTo: b/*\n---\n"
    assert front_matter_globs(text) == [(2, "a/*")]
    assert front_matter_globs(text, "applyTo") == [(3, "b/*")]


def test_braces_are_expanded() -> None:
    assert expand_braces("src/**/*.{ts,tsx}") == ["src/**/*.ts", "src/**/*.tsx"]
    assert expand_braces("{a,b}/{c,d}") == ["a/c", "a/d", "b/c", "b/d"]
    assert expand_braces("plain/*.py") == ["plain/*.py"]


@pytest.mark.parametrize(
    ("glob", "matches"),
    [
        ("src/**/*.py", True),
        ("**/*.py", True),
        ("*.py", True),  # no folder: any depth
        ("src/app/", True),
        ("src/app/*.{py,pyi}", True),
        ("docs/**/*.md", False),
        ("src/**/*.ts", False),
        ("src/*.{ts,tsx}", False),
    ],
)
def test_a_glob_is_stale_when_no_file_matches(glob: str, matches: bool) -> None:
    tree = Tree.of(["src/app/main.py", "README.md", "Makefile"])
    assert glob_matches_any(glob, tree) is matches


@pytest.mark.parametrize(
    ("glob", "path"),
    [
        ("*", "foo.py"),
        ("**", "a/b/foo.py"),
        ("**/*", "a/b/foo.py"),
        ("*.py", "foo.py"),
        ("**/*.py", "foo.py"),
        ("**/*.py", "a/b/foo.py"),
        ("src/*.py", "src/foo.py"),
        ("src/**/*.py", "src/foo.py"),
        ("src/**/*.py", "src/foo/bar/baz.py"),
        ("app/models/**/*.rb", "app/models/user.rb"),
        ("**/subdir/**/*.py", "subdir/foo.py"),
        ("**/subdir/**/*.py", "subdir/nested/bar.py"),
        ("**/subdir/**/*.py", "parent/subdir/baz.py"),  # each `**/` may be empty on its own
        ("**/subdir/**/*.py", "deep/parent/subdir/nested/qux.py"),
        ("**/tests/**/*.py", "pkg/tests/test_a.py"),
        ("{src/**/*.ts,lib/**}", "src/a.ts"),
        ("{**/tests/**/*.py,docs/**}", "pkg/tests/test_a.py"),
        ("/src/**/*.py", "src/a.py"),  # a leading slash means the repository root
    ],
)
def test_a_double_star_folder_may_be_empty(glob: str, path: str) -> None:
    assert glob_matches_any(glob, Tree.of([path]))


@pytest.mark.parametrize(
    ("glob", "path"),
    [
        ("**/tests/**/*.py", "src/a.py"),
        ("**/subdir/**/*.py", "foo.py"),
        ("{src/**/*.ts,lib/**}", "docs/a.ts"),
        ("/src/**/*.py", "lib/src/a.py"),
        ("**/" * 40 + "*.zz", "src/a.py"),  # must not try 2^40 patterns
    ],
)
def test_a_double_star_glob_that_matches_nothing_stays_stale(glob: str, path: str) -> None:
    assert not glob_matches_any(glob, Tree.of([path]))


COPILOT_FILE = ".github/instructions/api.instructions.md"
RULE = """\
---
description: Style of the app
globs: {globs}
alwaysApply: false
---
Keep handlers short.
"""


def _rule_project(root: Path, globs: str, extra: tuple[str, str] | None = None) -> None:
    _write(root, "src/app/main.py", "def main():\n    return 1\n")
    _write(root, ".cursor/rules/style.mdc", RULE.format(globs=globs))
    if extra:
        _write(root, *extra)
    _git(root, "init", "-q", ".")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "one")


def test_a_rule_whose_glob_matches_nothing_is_reported(tmp_path: Path) -> None:
    _rule_project(tmp_path, "src/**/*.py, docs/**/*.md, *.{ts,tsx}")
    found = _stale(_drift(tmp_path), ".cursor/rules/style.mdc")
    assert set(found) == {"docs/**/*.md"}  # the rule applies to src/, so `*.{ts,tsx}` is no problem
    finding = found["docs/**/*.md"]
    assert (finding.doc_line, finding.doc_role, finding.confidence) == (3, "agent", "medium")
    assert finding.kind == "reference" and finding.status == "stale"
    assert "matches no file" in finding.reason
    assert "never applies" not in finding.reason


@pytest.mark.parametrize(
    "rule", [".cursor/rules/style.mdc", ".windsurf/rules/style.md", COPILOT_FILE]
)
@pytest.mark.parametrize(
    ("globs", "stale"),
    [
        ("**/*.py, **/*.c, *.go, Dockerfile", set()),  # a list of file types, one of them used
        ("**/*.py, docs/**, **/lib/*.py", {"docs/**", "**/lib/*.py"}),  # a missing folder
        ("**/*.c, *.go, !**/*.py", {"**/*.c", "*.go"}),  # nothing matches: the rule is dead
    ],
)
def test_a_file_type_is_stale_only_when_the_whole_rule_is(
    tmp_path: Path, rule: str, globs: str, stale: set[str]
) -> None:
    key = "applyTo" if rule == COPILOT_FILE else "globs"
    _write(tmp_path, rule, f"---\ntrigger: glob\n{key}: {globs}\n---\nBe brief.\n")
    _write(tmp_path, "src/app/main.py", "def main():\n    return 1\n")
    _git(tmp_path, "init", "-q", ".")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "one")
    found = _stale(_drift(tmp_path), rule)
    assert set(found) == stale
    dead = "**/*.py" not in globs.split(", ")
    assert all(("never applies" in f.reason) is dead for f in found.values())


def test_a_rule_whose_globs_all_match_is_left_alone(tmp_path: Path) -> None:
    _rule_project(tmp_path, "src/**/*.py")
    assert _stale(_drift(tmp_path), ".cursor/rules/style.mdc") == {}


def test_globs_are_only_checked_in_cursor_rule_files(tmp_path: Path) -> None:
    other = ("docs/page.md", "---\nglobs: nothing/here/*.zz\n---\n# Page\n")
    _rule_project(tmp_path, "src/**/*.py", extra=other)
    run = _drift(tmp_path)
    assert [f for f in run.findings if f.subject == "nothing/here/*.zz"] == []


def test_a_nested_rule_may_name_files_from_its_own_folder() -> None:
    tree = Tree.of(["packages/web/src/app.tsx", "README.md"])
    assert glob_matches_any("src/**/*.tsx", tree, base="packages/web/")  # relative to its folder
    assert glob_matches_any("packages/web/**", tree, base="packages/web/")  # from the root
    assert not glob_matches_any("src/**/*.tsx", tree)  # a root rule: nothing at src/
    assert not glob_matches_any("lib/**", tree, base="packages/web/")


def test_a_nested_rule_with_folder_relative_globs_is_left_alone(tmp_path: Path) -> None:
    _write(tmp_path, "packages/web/src/app.tsx", "export const a = 1;\n")
    _write(tmp_path, "packages/web/.cursor/rules/ui.mdc", RULE.format(globs="src/**/*.tsx, lib/**"))
    _git(tmp_path, "init", "-q", ".")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "one")
    found = _stale(_drift(tmp_path), "packages/web/.cursor/rules/ui.mdc")
    assert set(found) == {"lib/**"}


@pytest.mark.parametrize(
    ("front", "line"),
    [
        ('applyTo: "src/**/*.py,docs/**/*.md"', 2),
        ('applyTo:\n- "src/**/*.py"\n- "docs/**/*.md"', 4),
    ],
)
def test_copilot_instructions_are_checked(tmp_path: Path, front: str, line: int) -> None:
    _project(tmp_path, [COPILOT_FILE], f"---\n{front}\n---\n{INSTRUCTIONS}")
    run = _drift(tmp_path)
    found = _stale(run, COPILOT_FILE)
    assert set(found) == {"make lint", "process_orders()", "src/app/other.py", "docs/**/*.md"}
    assert all(f.doc_role == "agent" for f in found.values())
    dead = found["docs/**/*.md"]
    assert (dead.doc_line, dead.confidence, dead.claim) == (line, "medium", "applyTo: docs/**/*.md")
    assert "matches no file" in dead.reason
    report = DriftReporter(run.findings, "repo").to_markdown()
    section = report[report.index("## Agent instructions") :].split("\n## ")[0]
    assert COPILOT_FILE in section


@pytest.mark.parametrize(
    ("path", "key"),
    [
        (".cursor/rules/style.mdc", "applyTo"),
        (COPILOT_FILE, "globs"),
        ("docs/page.md", "applyTo"),
        ("docs/page.md", "globs"),
    ],
)
def test_a_glob_key_counts_only_in_its_own_kind_of_file(
    tmp_path: Path, path: str, key: str
) -> None:
    other = (path, f"---\n{key}: nothing/here/*.zz\n---\n# Page\n")
    _rule_project(tmp_path, "src/**/*.py", extra=other)
    assert [f for f in _drift(tmp_path).findings if f.subject == "nothing/here/*.zz"] == []


def test_nested_copilot_instructions_may_name_files_from_their_own_folder(tmp_path: Path) -> None:
    path = "packages/web/.github/instructions/ui.instructions.md"
    _write(tmp_path, "packages/web/src/app.tsx", "export const a = 1;\n")
    _write(tmp_path, path, '---\napplyTo: "src/**/*.tsx, lib/**"\n---\nBe brief.\n')
    _git(tmp_path, "init", "-q", ".")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "one")
    assert set(_stale(_drift(tmp_path), path)) == {"lib/**"}


WINDSURF_RULE = """\
---
{front}
---
Keep handlers short.
"""


@pytest.mark.parametrize(
    ("front", "line"),
    [
        ("trigger: glob\nglobs: src/**/*.py, docs/**", 3),
        ('trigger: glob\nglobs: "src/**/*.py, docs/**"', 3),
        ("trigger: glob\nglobs:\n  - src/**/*.py\n  - docs/**", 5),
        ('trigger: "glob"\nglobs: src/**/*.py, docs/**', 3),
        ("globs: src/**/*.py, docs/**\ntrigger: 'glob' # by path", 2),
    ],
)
def test_a_windsurf_glob_rule_reports_each_dead_glob_once(
    tmp_path: Path, front: str, line: int
) -> None:
    rule = ".windsurf/rules/style.md"
    _rule_project(tmp_path, "src/**/*.py", extra=(rule, WINDSURF_RULE.format(front=front)))
    found = [f for f in _drift(tmp_path).findings if f.doc_file == rule]
    assert [(f.subject, f.doc_line, f.doc_role, f.confidence, f.status, f.kind) for f in found] == [
        ("docs/**", line, "agent", "medium", "stale", "reference")
    ]


@pytest.mark.parametrize(
    ("rule", "text"),
    [
        *(
            (".windsurf/rules/style.md", WINDSURF_RULE.format(front=f"{trigger}globs: docs/**"))
            for trigger in (
                "trigger: always_on\n",
                "trigger: manual\n",
                "trigger: model_decision\n",
                "",
            )
        ),
        (".windsurf/rules/style.md", "---\nglobs: docs/**\n---\ntrigger: glob\n"),
        (".cursor/rules/notes.md", WINDSURF_RULE.format(front="trigger: glob\nglobs: docs/**")),
        (".clinerules/notes.md", WINDSURF_RULE.format(front="trigger: glob\nglobs: docs/**")),
    ],
    ids=["always_on", "manual", "model_decision", "no-trigger", "body-trigger", "cursor", "cline"],
)
def test_globs_that_do_not_decide_when_a_rule_applies_are_left_alone(
    tmp_path: Path, rule: str, text: str
) -> None:
    _rule_project(tmp_path, "src/**/*.py", extra=(rule, text))
    assert _stale(_drift(tmp_path), rule) == {}


def test_a_nested_windsurf_rule_may_name_files_from_its_own_folder(tmp_path: Path) -> None:
    rule = "packages/web/.windsurf/rules/ui.md"
    _write(tmp_path, "packages/web/src/app.tsx", "export const a = 1;\n")
    _write(tmp_path, rule, WINDSURF_RULE.format(front="trigger: glob\nglobs: src/**/*.tsx, lib/**"))
    _git(tmp_path, "init", "-q", ".")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "one")
    assert set(_stale(_drift(tmp_path), rule)) == {"lib/**"}
