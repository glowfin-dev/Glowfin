"""End-to-end tests for ``glowfin drift`` and ``glowfin check`` (fake models and LLM)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from glowfin import cli
from glowfin.cli import _common
from tests.e2e.conftest import FakeLLM, make_state
from tests.e2e.test_drift_endpoint import _VERDICTS, CODE, index_drift_demo, make_drift_repo


@pytest.fixture
def project(tmp_path: Path) -> Path:
    """A committed project whose docs name a renamed function and misstate a default."""
    return make_drift_repo(tmp_path / "project")


def _drift(*args: str) -> Any:
    return CliRunner().invoke(cli.app, ["drift", *args])


def test_offline_json_is_clean_on_stdout(project: Path) -> None:
    result = _drift(str(project), "--no-llm", "--format", "json")
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)
    statuses = sorted((f["kind"], f["status"]) for f in report["findings"])
    assert statuses == [("reference", "stale"), ("value", "contradicted")]


def test_offline_drift_does_not_import_heavy_dependencies(project: Path) -> None:
    script = """
import json
import sys

from typer.testing import CliRunner
from glowfin import cli

result = CliRunner().invoke(cli.app, ["drift", sys.argv[1], "--no-llm"])

heavy_modules = [
    name for name in (
        "numpy",
        "lancedb",
        "pyarrow",
        "onnxruntime",
        "tokenizers",
    )
    if name in sys.modules
]

print(json.dumps({
    "exit_code": result.exit_code,
    "exception": repr(result.exception) if result.exception else None,
    "output": result.output,
    "heavy_modules": heavy_modules,
}))
"""
    completed = subprocess.run(
        [sys.executable, "-c", script, str(project)],
        capture_output=True,
        text=True,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr

    result = json.loads(completed.stdout)
    assert result["exit_code"] == 0, result["output"]
    assert result["exception"] is None
    assert "Documentation drift:" in result["output"]
    assert result["heavy_modules"] == []


def test_ci_fails_on_problems_and_baseline_accepts_them(project: Path, tmp_path: Path) -> None:
    failing = _drift(str(project), "--no-llm", "--ci", "--format", "github")
    assert failing.exit_code == 1
    assert failing.stdout.count("::warning file=README.md,line=") == 2
    assert "Documentation drift: 2 high-confidence findings." in failing.stderr

    baseline = tmp_path / "baseline.json"
    _drift(str(project), "--no-llm", "--format", "json", "--out", str(baseline))
    passing = _drift(str(project), "--no-llm", "--ci", "--baseline", str(baseline))
    assert passing.exit_code == 0, passing.output
    assert "No stale or contradicted documentation found." in passing.stdout


def test_sarif_file(project: Path, tmp_path: Path) -> None:
    out = tmp_path / "drift.sarif"
    result = _drift(str(project), "--no-llm", "--format", "sarif", "--out", str(out))
    assert result.exit_code == 0 and result.stdout == ""
    sarif = json.loads(out.read_text())
    assert len(sarif["runs"][0]["results"]) == 2


def test_several_outputs_from_one_run(project: Path, tmp_path: Path) -> None:
    sarif, summary, data = tmp_path / "d.sarif", tmp_path / "d.md", tmp_path / "d.json"
    result = _drift(
        str(project),
        "--no-llm",
        "--format",
        "github",
        "--out",
        str(sarif),
        "--out",
        str(summary),
        "--out",
        str(data),
    )
    assert result.exit_code == 0, result.output
    assert result.stdout.count("::warning ") == 2  # annotations still reach the runner
    assert json.loads(sarif.read_text())["version"] == "2.1.0"
    assert summary.read_text(encoding="utf-8").startswith("# Documentation drift")
    assert len(json.loads(data.read_text())["findings"]) == 2


def test_changed_since_reports_only_what_the_change_caused(project: Path) -> None:
    unchanged = _drift(str(project), "--no-llm", "--ci", "--changed-since", "HEAD")
    assert unchanged.exit_code == 0, unchanged.output

    (project / "router.py").write_text(CODE.replace("int = 10", "int = 15"))
    changed = _drift(str(project), "--no-llm", "--format", "json", "--changed-since", "HEAD")
    report = json.loads(changed.stdout)
    assert [(f["kind"], f["status"]) for f in report["findings"]] == [("value", "contradicted")]

    bad_ref = _drift(str(project), "--no-llm", "--changed-since", "no-such-ref")
    assert bad_ref.exit_code == 1


def test_bad_format_is_rejected(project: Path) -> None:
    assert _drift(str(project), "--no-llm", "--format", "xml").exit_code == 2


@pytest.fixture
def indexed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Any, str]:
    state = make_state(tmp_path, _VERDICTS)
    repo_id = index_drift_demo(state, tmp_path)
    monkeypatch.setattr("glowfin.api.engine.build_state", lambda: state)
    monkeypatch.setattr(_common, "ensure_models", lambda: None)
    monkeypatch.setattr(_common, "preload_models", lambda: None)
    return state, repo_id


def test_drift_on_an_indexed_repo_uses_the_llm(indexed: tuple[Any, str]) -> None:
    _, repo_id = indexed
    result = _drift("--repo", repo_id, "--format", "json")
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)
    kinds = sorted(f["kind"] for f in report["findings"])
    assert kinds == ["claim", "reference", "value"]


def test_check_reports_a_stale_name(indexed: tuple[Any, str]) -> None:
    _, repo_id = indexed
    result = CliRunner().invoke(cli.app, ["check", "Call `handle_routes` first.", "-r", repo_id])
    assert result.exit_code == 1
    printed = " ".join(result.stdout.split())  # rich wraps long lines
    assert "Names something that doesn't exist in the code" in printed
    assert "It is now `handle_route`." in printed


def test_check_a_supported_statement(indexed: tuple[Any, str]) -> None:
    _, repo_id = indexed
    result = CliRunner().invoke(
        cli.app, ["check", "handle_route strips slashes from the path.", "-r", repo_id]
    )
    assert result.exit_code == 0, result.output
    assert "Supported by the code" in result.stdout


def test_unanswered_cli_check_and_drift(indexed: tuple[Any, str]) -> None:
    state, repo_id = indexed
    state.llm_factory = lambda: FakeLLM("")
    check = CliRunner().invoke(
        cli.app, ["check", "handle_route strips slashes from the path.", "-r", repo_id]
    )
    assert check.exit_code == 1
    assert "statement wasn't checked" in " ".join(check.output.split())
    drift = _drift("--repo", repo_id)
    assert drift.exit_code == 0
    assert "Couldn't be checked: **1**" in drift.stdout
    assert "gave no usable answer" in " ".join(drift.output.split())


def test_fix_edits_the_docs_where_the_fix_is_certain(project: Path) -> None:
    result = _drift(str(project), "--no-llm", "--fix", "--format", "json")
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)
    value = next(f for f in report["findings"] if f["kind"] == "value")
    assert value["fix"] == [
        {
            "line": 5,
            "before": "| `request_timeout` | `30` | Seconds before a request is abandoned. |",
            "after": "| `request_timeout` | `10` | Seconds before a request is abandoned. |",
        }
    ]
    assert "Fixed" in result.stderr and "README.md" in result.stderr
    readme = (project / "README.md").read_text(encoding="utf-8")
    assert "| `request_timeout` | `10` |" in readme
    again = _drift(str(project), "--no-llm", "--fix")
    assert "Nothing to fix automatically." in again.stderr


def test_bad_confidence_options_are_rejected(project: Path) -> None:
    bad_min = _drift(str(project), "--no-llm", "--min-confidence", "nope")
    assert bad_min.exit_code == 2
    assert "--min-confidence must be high, medium or low." in bad_min.stderr

    bad_fail = _drift(str(project), "--no-llm", "--fail-on", "nope")
    assert bad_fail.exit_code == 2
    assert "--fail-on must be high, medium or low." in bad_fail.stderr

    bad_fix = _drift(str(project), "--no-llm", "--fix-confidence", "low")
    assert bad_fix.exit_code == 2
    assert "--fix-confidence must be high or medium." in bad_fix.stderr


def test_dismiss_hides_a_finding(project: Path, tmp_path: Path) -> None:
    baseline = tmp_path / "base.json"
    _drift(str(project), "--no-llm", "--format", "json", "--out", str(baseline))
    data = json.loads(baseline.read_text(encoding="utf-8"))
    fp = data["findings"][0]["fingerprint"]

    result = _drift(str(project), "--no-llm", "--format", "json", "--dismiss", fp)
    assert result.exit_code == 0, result.output
    after = json.loads(result.stdout)
    # JSON lists every finding, including the dismissed ones marked suppressed.
    assert len(after["findings"]) == len(data["findings"])
    assert after["counts"]["suppressed"] == 1
    dismissed = next(f for f in after["findings"] if f["fingerprint"] == fp)
    assert dismissed["suppressed"] is True
    assert sum(1 for f in after["findings"] if not f["suppressed"]) == len(data["findings"]) - 1


def test_bad_baseline_is_an_error(project: Path, tmp_path: Path) -> None:
    missing = tmp_path / "nope.json"
    result = _drift(str(project), "--no-llm", "--baseline", str(missing))
    assert result.exit_code == 1
    assert "Can't read the baseline" in result.stderr

    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    result = _drift(str(project), "--no-llm", "--baseline", str(broken))
    assert result.exit_code == 1
    assert "Can't read the baseline" in result.stderr


def test_drift_indexes_path_and_reports_usage_and_errors(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from glowfin.drift.reporter import DriftReporter

    state = make_state(tmp_path, _VERDICTS)
    monkeypatch.setattr("glowfin.api.engine.build_state", lambda: state)
    monkeypatch.setattr(_common, "ensure_models", lambda: None)
    monkeypatch.setattr(_common, "preload_models", lambda: None)

    # repo is None and no_llm is False: indexes the path, then runs drift with LLM
    result = _drift(str(project), "--format", "json")
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)
    assert {f["kind"] for f in report["findings"]} == {"claim", "reference", "value"}

    # usage is printed to stderr when present
    async def with_usage(*a: object, **kw: object) -> DriftReporter:
        reporter = DriftReporter([], repo_name="x")
        reporter.usage = {"provider": "p", "model": "m", "calls": 2, "prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7, "cost_usd": 0.01}
        return reporter

    monkeypatch.setattr("glowfin.api.engine.run_drift", with_usage)
    result = _drift(str(project), "--format", "json")
    assert result.exit_code == 0, result.output
    assert "tokens" in result.stderr.lower() or "p/" in result.stderr

    # LLM/index errors surface as a clean CLI error
    from glowfin.api.engine import IndexOutdatedError, LLMUnavailableError

    async def outdated(*a: object, **kw: object) -> DriftReporter:
        raise IndexOutdatedError("index is old")

    monkeypatch.setattr("glowfin.api.engine.run_drift", outdated)
    result = _drift(str(project), "--format", "json")
    assert result.exit_code == 1
    assert "index is old" in result.stderr

    async def no_llm_available(*a: object, **kw: object) -> DriftReporter:
        raise LLMUnavailableError("no llm")

    monkeypatch.setattr("glowfin.api.engine.run_drift", no_llm_available)
    result = _drift(str(project), "--format", "json")
    assert result.exit_code == 1
    assert "no llm" in result.stderr


def test_offline_drift_rejects_missing_dir_and_prints_notice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing = tmp_path / "nope"
    result = _drift(str(missing), "--no-llm")
    assert result.exit_code == 1
    assert "Not a directory" in result.stderr

    # notice is printed when the reporter has one
    from glowfin.drift.reporter import DriftReporter

    async def fake_report(*a: object, **kw: object) -> tuple[DriftReporter, Path]:
        root = tmp_path / "repo"
        root.mkdir(exist_ok=True)
        reporter = DriftReporter([], repo_name="x")
        reporter.notice = "heads up"
        return reporter, root

    monkeypatch.setattr("glowfin.cli.drift._drift_report", fake_report)
    monkeypatch.setattr("glowfin.cli.drift._drift_settings", lambda: type("S", (), {"min_confidence": "medium", "fail_on": "high", "ci_mode": False})())
    result = _drift(str(tmp_path), "--no-llm")
    assert result.exit_code == 0, result.output
    assert "heads up" in result.stderr


def test_ci_mode_from_settings_and_untrusted_history(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # ci_mode from settings makes drift fail like --ci
    monkeypatch.setattr(
        "glowfin.cli.drift._drift_settings",
        lambda: type("S", (), {"min_confidence": "medium", "fail_on": "high", "ci_mode": True})(),
    )
    result = _drift(str(project), "--no-llm")
    assert result.exit_code == 1
    assert "Documentation drift:" in result.stderr

    # when nothing fails but git history is untrusted, CI still fails
    from glowfin.drift.reporter import DriftReporter

    async def clean_report(*a: object, **kw: object) -> tuple[DriftReporter, Path]:
        return DriftReporter([], repo_name="x"), project

    class FakeHistory:
        def __init__(self, root: Path) -> None:
            self.untrusted = "dubious ownership"

    monkeypatch.setattr("glowfin.cli.drift._drift_report", clean_report)
    monkeypatch.setattr("glowfin.drift.history.History", FakeHistory)
    result = _drift(str(project), "--no-llm")
    assert result.exit_code == 1
    assert "dubious ownership" in result.stderr


def test_drift_on_indexed_repo_no_llm(indexed: tuple[Any, str]) -> None:
    _, repo_id = indexed
    result = _drift("--repo", repo_id, "--no-llm", "--format", "json")
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)
    kinds = sorted(f["kind"] for f in report["findings"])
    assert kinds == ["reference", "value"]
