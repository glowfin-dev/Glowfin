"""Fail when a lockfile pins a package version with a known vulnerability.

Used by .github/workflows/dependencies.yml. OSV-Scanner (https://google.github.io/osv-scanner/)
looks up every version in the repository's lockfiles in the OSV database; this script runs it and
says which package is at fault, where, and which version fixes it.

With ``--base <commit>`` only the vulnerable versions that commit didn't already have count, so a
pull request answers for what it adds and not for an advisory published since. Without it,
everything counts.

Vulnerabilities accepted for now are listed, with a reason, in osv-scanner.toml.

Standard library only, so it runs without installing the project.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
LOCKFILES = ("uv.lock", "package-lock.json")
CONFIG = "osv-scanner.toml"

# OSV-Scanner's exit codes. Any other means the scan itself failed, which must not pass as "clean".
SCAN_CLEAN, SCAN_VULNERABLE = 0, 1


class ScanError(Exception):
    """The scan couldn't be completed, so nothing is known about the dependencies."""


@dataclass(frozen=True, order=True)
class Finding:
    """One locked package version with known vulnerabilities."""

    lockfile: str
    package: str
    version: str
    advisories: tuple[str, ...]
    severity: str = ""  # the highest CVSS score
    fixed: str = ""  # the version that fixes every advisory, when there is one

    @property
    def key(self) -> tuple[str, str, str]:
        return (self.lockfile, self.package, self.version)

    @property
    def fix(self) -> str:
        return f"upgrade to {self.fixed} or later" if self.fixed else "no version fixes it all yet"


def url(advisory: str) -> str:
    return f"https://osv.dev/vulnerability/{advisory}"


def git(*args: str) -> bytes:
    done = subprocess.run(["git", *args], cwd=ROOT, capture_output=True)
    if done.returncode:
        raise ScanError(f"git {' '.join(args)}: {done.stderr.decode(errors='replace').strip()}")
    return done.stdout


def lockfiles_at(commit: str) -> list[str]:
    """The lockfiles in ``commit``, as paths from the repository root."""
    names = git("ls-tree", "-r", "-z", "--name-only", commit).decode().split("\0")
    return sorted(name for name in names if Path(name).name in LOCKFILES)


def scan(scanner: str, commit: str) -> list[Finding]:
    """Scan the lockfiles as they are in ``commit``, under today's exceptions."""
    names = lockfiles_at(commit)
    if not names:
        return []
    with tempfile.TemporaryDirectory() as folder:
        tree = Path(folder).resolve()
        for name in names:
            copy = tree / name
            copy.parent.mkdir(parents=True, exist_ok=True)
            copy.write_bytes(git("show", f"{commit}:{name}"))
        report = tree / "report.json"
        command = [scanner, "scan", "source", "--config", str(ROOT / CONFIG)]
        command += ["--format", "json", "--output-file", str(report)]
        for name in names:
            command += ["--lockfile", str(tree / name)]
        done = subprocess.run(command, capture_output=True, text=True)
        if done.returncode not in (SCAN_CLEAN, SCAN_VULNERABLE) or not report.exists():
            raise ScanError(f"OSV-Scanner exited with {done.returncode}:\n{done.stderr.strip()}")
        return findings(json.loads(report.read_text(encoding="utf-8")), tree)


def findings(report: dict[str, Any], tree: Path) -> list[Finding]:
    """The findings in an OSV-Scanner JSON report on the lockfiles under ``tree``."""
    found = []
    for result in report.get("results") or []:
        lockfile = Path(result["source"]["path"]).relative_to(tree).as_posix()
        for entry in result.get("packages") or []:
            name, version = entry["package"]["name"], entry["package"]["version"]
            details = {item["id"]: item for item in entry.get("vulnerabilities") or []}
            # A group is one vulnerability under all its names (GHSA, PYSEC).
            groups = entry.get("groups") or []
            if not groups:
                continue
            fixes = []
            for group in groups:
                known = [fixed_version(details[i], name, version) for i in group["ids"]]
                fixes.append(min(filter(None, known), key=_order, default=""))
            scores = [group["max_severity"] for group in groups if group.get("max_severity")]
            found.append(
                Finding(
                    lockfile=lockfile,
                    package=name,
                    version=version,
                    advisories=tuple(sorted(group["ids"][0] for group in groups)),
                    severity=max(scores, key=float, default=""),
                    fixed=max(fixes, key=_order) if all(fixes) else "",
                )
            )
    return sorted(found)


def fixed_version(advisory: dict[str, Any], package: str, version: str) -> str:
    """The first version after ``version`` that fixes ``advisory``, or "" if there is none."""
    fixes = {
        event["fixed"]
        for affected in advisory.get("affected") or []
        if affected.get("package", {}).get("name") == package
        for span in affected.get("ranges") or []
        if span.get("type") != "GIT"  # those name commits, not versions
        for event in span.get("events") or []
        if "fixed" in event
    }
    later = [fix for fix in fixes if _order(fix) > _order(version)]
    return min(later, key=_order, default="")


def _order(version: str) -> tuple[int, ...]:
    """Sorts release versions; enough to pick a fix to suggest."""
    return tuple(int(number) for number in re.findall(r"\d+", version))


def added(now: list[Finding], before: list[Finding]) -> list[Finding]:
    known = {finding.key for finding in before}
    return [finding for finding in now if finding.key not in known]


def annotation(finding: Finding) -> str:
    """A GitHub Actions error, shown on the run and beside the lockfile in the pull request."""
    message = (
        f"{finding.package} {finding.version} has known vulnerabilities "
        f"({', '.join(finding.advisories)}). Fix: {finding.fix}."
    )
    return f"::error file={finding.lockfile},title=Vulnerable dependency::{message}"


def table(found: list[Finding]) -> str:
    """The job summary."""
    lines = [
        "### Vulnerable dependencies",
        "",
        "| Lockfile | Package | Version | Advisories | Highest severity (CVSS) | Fix |",
        "|---|---|---|---|---|---|",
    ]
    for item in found:
        links = ", ".join(f"[{advisory}]({url(advisory)})" for advisory in item.advisories)
        lines.append(
            f"| `{item.lockfile}` | `{item.package}` | {item.version} "
            f"| {links} | {item.severity or 'not scored'} | {item.fix} |"
        )
    lines += ["", f"No fix, or not a risk here? Add it to `{CONFIG}` with a reason."]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--scanner", default="osv-scanner", help="the OSV-Scanner program")
    parser.add_argument("--base", help="report only what this commit doesn't already have")
    args = parser.parse_args(argv)

    try:
        found = scan(args.scanner, "HEAD")
        if found and args.base:
            found = added(found, scan(args.scanner, args.base))
    except (ScanError, OSError) as error:
        print(f"Could not check the dependencies: {error}", file=sys.stderr)
        return 2

    if not found:
        print("No vulnerable versions added." if args.base else "No vulnerable versions.")
        return 0
    for finding in found:
        if os.environ.get("GITHUB_ACTIONS"):
            print(annotation(finding))
        else:
            print(f"{finding.lockfile}: {finding.package} {finding.version} is vulnerable")
            print(*(f"  {url(advisory)}" for advisory in finding.advisories), sep="\n")
            print(f"  Fix: {finding.fix}")
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as file:
            file.write(table(found))
    return 1


if __name__ == "__main__":
    sys.exit(main())
