"""The dependency check (scripts/check_dependencies.py), with a stand-in for OSV-Scanner."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

import check_dependencies as check  # noqa: E402

OLD = check.Finding("uv.lock", "old", "1.0.0", ("GHSA-old",), "5.3", "1.0.1")
NEW = check.Finding("frontend/package-lock.json", "new", "2.0.0", ("GHSA-new",), "9.8", "2.1.0")


def advisory(
    *fixes: str, name: str = "GHSA-demo", package: str = "demo", kind: str = "SEMVER"
) -> dict[str, Any]:
    events = [event for fix in fixes for event in ({"introduced": "0"}, {"fixed": fix})]
    affected = {"package": {"name": package}, "ranges": [{"type": kind, "events": events}]}
    return {"id": name, "affected": [affected]}


def read(tree: Path, *advisories: dict[str, Any], groups: list[dict[str, Any]]) -> check.Finding:
    """The finding for demo 1.2.3 in website/package-lock.json."""
    entry = {
        "package": {"name": "demo", "version": "1.2.3"},
        "groups": groups,
        "vulnerabilities": list(advisories),
    }
    source = {"path": str(tree / "website" / "package-lock.json")}
    [finding] = check.findings({"results": [{"source": source, "packages": [entry]}]}, tree)
    return finding


@pytest.fixture
def scans(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[check.Finding]]:
    """What the scan finds, by commit."""
    found: dict[str, list[check.Finding]] = {"HEAD": [], "base": []}
    monkeypatch.setattr(check, "scan", lambda scanner, commit: found[commit])
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    return found


def test_one_finding_per_package_with_the_version_that_fixes_it_all(tmp_path: Path) -> None:
    finding = read(
        tmp_path,
        advisory("1.2.4", name="GHSA-a"),
        advisory("1.2.4", name="PYSEC-a"),
        advisory("1.10.0", name="GHSA-b"),
        groups=[
            {"ids": ["GHSA-a", "PYSEC-a"], "max_severity": "9.8"},
            {"ids": ["GHSA-b"], "max_severity": "10.0"},
        ],
    )
    assert finding == check.Finding(
        "website/package-lock.json", "demo", "1.2.3", ("GHSA-a", "GHSA-b"), "10.0", "1.10.0"
    )


def test_no_fix_is_suggested_when_one_advisory_has_none(tmp_path: Path) -> None:
    finding = read(
        tmp_path,
        advisory("1.2.4", name="GHSA-a"),
        advisory(name="GHSA-b"),
        groups=[{"ids": ["GHSA-a"]}, {"ids": ["GHSA-b"]}],
    )
    assert finding.fixed == "" and "no version fixes it all yet" in check.annotation(finding)


def test_fix_is_the_next_fixed_version() -> None:
    assert check.fixed_version(advisory("6.0.1", "7.10.0", "7.9.0"), "demo", "7.2.0") == "7.9.0"
    assert check.fixed_version(advisory(), "demo", "7.2.0") == ""
    assert check.fixed_version(advisory("8.0.0", package="other"), "demo", "7.2.0") == ""
    assert check.fixed_version(advisory("9999abc", kind="GIT"), "demo", "7.2.0") == ""


def test_pull_request_fails_for_what_it_adds(
    scans: dict[str, list[check.Finding]], capsys: pytest.CaptureFixture[str]
) -> None:
    scans["HEAD"], scans["base"] = [OLD, NEW], [OLD]
    assert check.main(["--base", "base"]) == 1
    out = capsys.readouterr().out
    assert "frontend/package-lock.json: new 2.0.0 is vulnerable" in out
    assert "GHSA-new" in out and "upgrade to 2.1.0" in out
    assert "GHSA-old" not in out


def test_pull_request_passes_with_only_old_vulnerabilities(
    scans: dict[str, list[check.Finding]],
) -> None:
    scans["HEAD"] = scans["base"] = [OLD]
    assert check.main(["--base", "base"]) == 0


def test_full_check_reports_everything(
    scans: dict[str, list[check.Finding]],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary.md"))
    scans["HEAD"] = [OLD]
    assert check.main([]) == 1
    assert capsys.readouterr().out.startswith("::error file=uv.lock,")
    assert "| `uv.lock` | `old` | 1.0.0 |" in (tmp_path / "summary.md").read_text()


def test_failed_scan_is_not_a_pass(capsys: pytest.CaptureFixture[str]) -> None:
    assert check.main(["--scanner", "no-such-osv-scanner"]) == 2
    assert "Could not check the dependencies" in capsys.readouterr().err
