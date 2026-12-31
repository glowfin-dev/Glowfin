"""Tests for documentation pages that contradict each other (no LLM)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import cast

import pytest

from glowfin.config import Config
from glowfin.drift.changes import Change
from glowfin.drift.findings import DriftFinding
from glowfin.drift.reporter import DriftReporter
from glowfin.drift.runner import OfflineState, check_statements, detect_drift
from glowfin.drift.statements import Statement
from glowfin.generation.llm import BaseLLMClient
from glowfin.storage.metadata import RepoRecord


def _check(root: Path, files: dict[str, str]) -> list[DriftFinding]:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    record = RepoRecord(id="offline", name="demo", source=str(root))
    run = asyncio.run(detect_drift(OfflineState(Config(), root), record, llm=None))
    return [f for f in run.findings if f.status == "contradicted"]


def _page(name: str, value: str) -> str:
    return f"# Limits\n\n`{name}` defaults to {value}.\n"


def test_two_pages_that_disagree_are_reported_with_both_places(tmp_path: Path) -> None:
    [finding] = _check(
        tmp_path,
        {
            "docs/limits.md": _page("request_timeout", "30s"),
            "docs/faq.md": _page("request_timeout", "60s"),
            "docs/setup.md": _page("request_timeout", "30 seconds"),
        },
    )
    assert (finding.doc_file, finding.doc_line) == ("docs/faq.md", 3)
    assert finding.reason == (
        "This page says `request_timeout` defaults to `60s`; `docs/limits.md:3` says `30s`."
    )
    assert finding.confidence == "medium"
    assert finding.suggestion is None and finding.fix is None


@pytest.mark.parametrize("other", ["30 seconds", "30", "0.5 minutes", "`30s`"])
def test_spellings_of_one_value_agree(tmp_path: Path, other: str) -> None:
    pages = {
        "docs/a.md": _page("request_timeout", "30s"),
        "docs/b.md": _page("request_timeout", other),
    }
    assert _check(tmp_path, pages) == []


def test_a_flag_two_subcommands_share_is_not_reported(tmp_path: Path) -> None:
    pages = {
        "docs/serve.md": _page("--max-items", "10"),
        "docs/export.md": _page("--max-items", "500"),
    }
    assert _check(tmp_path, pages) == []


def test_a_name_several_files_define_is_not_reported(tmp_path: Path) -> None:
    pages = {
        "docs/a.md": _page("max_chunk_age", "2h"),
        "docs/b.md": _page("max_chunk_age", "1h"),
        "ingester.go": 'type A struct {\n\tAge Duration `yaml:"max_chunk_age"`\n}\n',
    }
    assert len(_check(tmp_path, pages)) == 1
    pages["pattern.go"] = pages["ingester.go"]
    assert _check(tmp_path, pages) == []


def test_a_name_the_code_does_not_know_may_differ_between_sibling_folders(tmp_path: Path) -> None:
    pages = {
        "docs/router/values.md": _page("replica_count", "1"),
        "docs/worker/values.md": _page("replica_count", "2"),
    }
    assert _check(tmp_path, pages) == []
    assert _check(tmp_path, {"docs/index.md": _page("replica_count", "2")}) == []


def test_a_name_the_code_does_not_know_is_compared_with_an_inner_folder(tmp_path: Path) -> None:
    pages = {
        "docs/index.md": _page("replica_count", "1"),
        "docs/worker/values.md": _page("replica_count", "2"),
    }
    assert len(_check(tmp_path, pages)) == 1


def test_an_environment_variable_is_compared_across_folders(tmp_path: Path) -> None:
    pages = {
        "docs/features/sso.md": _page("OAUTH_MAX_SESSIONS", "10"),
        "docs/reference/env.md": _page("OAUTH_MAX_SESSIONS", "20"),
    }
    assert len(_check(tmp_path, pages)) == 1


@pytest.mark.parametrize("name", ["timeout", "port", "size", "PORT", "tls.insecure_skip_verify"])
def test_a_name_many_things_have_is_not_reported(tmp_path: Path, name: str) -> None:
    pages = {"docs/client.md": _page(name, "`30`"), "docs/server.md": _page(name, "`60`")}
    assert _check(tmp_path, pages) == []


def test_a_short_environment_variable_may_differ_between_services(tmp_path: Path) -> None:
    pages = {
        "docs/api/env.md": _page("LOG_LEVEL", "`info`"),
        "docs/worker/env.md": _page("LOG_LEVEL", "`debug`"),
    }
    assert _check(tmp_path, pages) == []


def test_a_contributing_guide_is_compared_too(tmp_path: Path) -> None:
    pages = {
        "CONTRIBUTING.md": _page("request_timeout", "30s"),
        "docs/limits.md": _page("request_timeout", "60s"),
    }
    assert len(_check(tmp_path, pages)) == 1


def test_an_unset_default_in_the_code_settles_nothing(tmp_path: Path) -> None:
    pages = {
        "docs/a.md": _page("max_retries", "3"),
        "docs/b.md": _page("max_retries", "5"),
        "config.py": "class Config:\n    max_retries: int | None = None\n",
    }
    assert len(_check(tmp_path, pages)) == 1


@pytest.mark.parametrize(
    ("one", "two"),
    [
        ("content/docs/env.md", "content/v1.21-docs/env.md"),
        ("docs/v1/env.md", "docs/v2/env.md"),
        ("docs/v1.md", "docs/v2.md"),
    ],
)
def test_pages_of_different_releases_are_not_compared(tmp_path: Path, one: str, two: str) -> None:
    pages = {one: _page("OAUTH_MAX_SESSIONS", "10"), two: _page("OAUTH_MAX_SESSIONS", "20")}
    assert _check(tmp_path, pages) == []


def test_the_unit_in_the_name_counts(tmp_path: Path) -> None:
    pages = {
        "docs/a.md": _page("cache_ttl_hours", "24"),
        "docs/b.md": _page("cache_ttl_hours", "1 day"),
    }
    assert _check(tmp_path, pages) == []
    pages["docs/b.md"] = _page("cache_ttl_hours", "24 minutes")
    assert len(_check(tmp_path, pages)) == 1


@pytest.mark.parametrize("name", ["request_timeout", "REQUEST_TIMEOUT", "MYAPP_REQUEST_TIMEOUT"])
def test_a_name_the_code_sets_is_skipped_even_in_a_contributing_guide(
    tmp_path: Path, name: str
) -> None:
    pages = {
        "CONTRIBUTING.md": _page(name, "60"),
        "SUPPORT.md": _page(name, "30"),
        "settings.py": "class Settings(BaseSettings):\n    request_timeout: int = 30\n",
    }
    assert _check(tmp_path, pages) == []


@pytest.mark.parametrize(
    ("one", "two"),
    [
        ("`max_projects` defaults to 10 on the free plan.", "50 on the paid plan"),
        ("On the free plan, `max_projects` defaults to 10.", "50"),
        ("`max_projects` defaults to 10 (free).", "50 (paid)"),
        ("`max_projects` defaults to 10 for guests.", "50 for members"),
    ],
)
def test_a_value_for_one_case_is_not_compared(tmp_path: Path, one: str, two: str) -> None:
    pages = {"docs/a.md": f"# Limits\n\n{one}\n", "docs/b.md": _page("max_projects", two)}
    assert _check(tmp_path, pages) == []


def test_a_name_two_java_classes_define_is_not_reported(tmp_path: Path) -> None:
    java = "class {} {{\n    private static final int maxRetries = 3;\n}}\n"
    pages = {
        "docs/a.md": _page("maxRetries", "3"),
        "docs/b.md": _page("maxRetries", "5"),
        "src/Client.java": java.format("Client"),
    }
    assert len(_check(tmp_path, pages)) == 1
    assert _check(tmp_path, {"src/Server.java": java.format("Server")}) == []
    (tmp_path / "src/Server.java").unlink()
    both = java.format("Client") + java.format("Server")
    assert _check(tmp_path, {"src/Client.java": both}) == []


def test_its_id_is_not_the_one_of_the_code_check(tmp_path: Path) -> None:
    pages = {
        "docs/a.md": _page("request_timeout", "30"),
        "docs/b.md": _page("request_timeout", "60"),
    }
    [by_page] = _check(tmp_path, pages)
    code = {"config.py": "class Config:\n    request_timeout: int = 30\n"}
    [by_code] = [f for f in _check(tmp_path, code) if f.code_file]
    assert (by_page.doc_file, by_page.claim) == (by_code.doc_file, by_code.claim)
    assert by_page.fingerprint != by_code.fingerprint


def test_both_lines_are_kept_from_the_model(tmp_path: Path) -> None:
    root = tmp_path
    offered: list[str] = []

    def record(statement: Statement) -> bool:
        offered.append(statement.text)
        return False

    texts = {"docs/a.md": "30", "docs/b.md": "60", "docs/c.md": "in the `Config` class"}
    statements = [
        Statement(doc, 3, f"`request_timeout` defaults to {value}.", "Limits")
        for doc, value in texts.items()
    ]
    asyncio.run(
        check_statements(
            OfflineState(Config(), root),
            RepoRecord(id="offline", name="demo", source=str(root)),
            statements,
            llm=cast(BaseLLMClient, object()),
            llm_filter=record,
        )
    )
    assert offered == [statements[2].text]


def test_a_value_the_code_settles_is_left_to_the_value_check(tmp_path: Path) -> None:
    [finding] = _check(
        tmp_path,
        {
            "docs/a.md": _page("request_timeout", "30"),
            "docs/b.md": _page("request_timeout", "60"),
            "config.py": "class Config:\n    request_timeout: int = 30\n",
        },
    )
    assert finding.doc_file == "docs/b.md" and finding.code_file == "config.py"


def test_a_page_with_several_values_says_nothing(tmp_path: Path) -> None:
    both = "`max_upload_mb` defaults to 10. On paid plans, `max_upload_mb` defaults to 50.\n"
    pages = {"docs/a.md": both, "docs/b.md": _page("max_upload_mb", "50")}
    assert _check(tmp_path, pages) == []


def test_old_releases_are_not_compared(tmp_path: Path) -> None:
    pages = {
        "docs/limits.md": _page("request_timeout", "30s"),
        "docs/migration.md": _page("request_timeout", "60s"),
    }
    assert _check(tmp_path, pages) == []


def test_reports_show_the_other_page_and_do_not_fail_ci(tmp_path: Path) -> None:
    pages = {
        "docs/a.md": _page("request_timeout", "30s"),
        "docs/b.md": _page("request_timeout", "60s"),
    }
    [finding] = _check(tmp_path, pages)
    report = DriftReporter([finding])
    assert report.problems and report.failing() == []
    assert "- **Other page:** `docs/a.md:3`" in report.to_markdown()
    [result] = report.to_sarif()["runs"][0]["results"]
    assert result["ruleId"] == "contradicting-pages"
    [related] = result["relatedLocations"]
    assert related["physicalLocation"]["artifactLocation"]["uri"] == "docs/a.md"
    assert Change(frozenset({"docs/a.md"}), frozenset()).caused(finding)
