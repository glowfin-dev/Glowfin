"""Recall of ``check_pr`` on real merged PRs with deliberately wrong claims planted.

Takes 54 merged PRs (9 from each of the 6 repositories in ``check_pr_audit.json`` and
``check_pr_fresh_audit.json``). For each PR it plants independent wrong claims into a
copy of the real description and checks whether ``check_pr`` catches each one:

* ``missing``: appends a claim about a function that does not exist at ``HEAD``;
* ``untouched``: picks a real function or class defined in an unmodified file at ``HEAD``
  (and absent from the diff) and claims the PR updated it;
* ``no_tests``: when no test file changed, appends ``"Adds unit tests."``;
* ``no_docs``: when no documentation file changed, appends ``"Updates the docs."``.

No LLM, no index; only Git objects are read.

    uv run python -m tests.eval.check_pr_planted
    uv run python -m tests.eval.check_pr_planted --write-report
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import tempfile
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from glowfin.drift.changes import pr_changes
from glowfin.drift.check_pr import PRWarning, check_pr
from glowfin.drift.docset import is_doc_path
from glowfin.drift.history import History
from glowfin.drift.statements import read_statements
from glowfin.ingestion.parser import TreeSitterParser
from glowfin.ingestion.walker import detect_language
from glowfin.retrieval.router import is_test_path

EVAL_DIR = Path(__file__).parent
DEV_AUDIT = EVAL_DIR / "check_pr_audit.json"
FRESH_AUDIT = EVAL_DIR / "check_pr_fresh_audit.json"
REPORT = EVAL_DIR / "check_pr_planted_results.md"
PER_REPO = 9


_TEST_CLAIMS = (
    "Adds unit tests.",
    "Tests added.",
    "Added two unit tests.",
    "Unit tests were added.",
)
_DOC_CLAIMS = (
    "Updates the docs.",
    "Docs updated.",
    "Documentation updated.",
    "Docs have been updated.",
)
_MISSING_CLAIMS = (
    "Fixes the timeout in `nonexistent_helper`.",
    "Updates `nonexistent_helper` to validate inputs.",
    "Removes `nonexistent_helper`.",
)
_UNTOUCHED_CLAIMS = (
    "Updates `{name}`.",
    "Fixes a bug in `{name}`.",
    "Simplifies `{name}`.",
)


@dataclass(frozen=True)
class PlantedCase:
    repo: str
    url: str
    kind: str  # "missing" | "untouched" | "no_tests" | "no_docs"
    subject: str
    claim: str
    caught: bool


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), *args], check=True, stdout=subprocess.DEVNULL)


def match_planted_warning(
    baseline: Iterable[PRWarning],
    warnings: Iterable[PRWarning],
    kind: str,
    subject: str,
    claim: str,
) -> bool:
    """Credit only a new warning attributable to the injected statement."""
    expected = {PRWarning(kind, subject, s.text) for s in read_statements("pr.md", claim)}
    return bool(expected.intersection(set(warnings).difference(baseline)))


def _pick_untouched_symbol(
    history: History,
    changed_paths: set[str],
    diff_text: str,
    parser: TreeSitterParser,
) -> str | None:
    """Find one real, unmodified function or class name that never appears in the diff."""
    tree = history.tree("HEAD")
    candidates: dict[str, list[str]] = {}
    for path, sha in sorted(tree.items()):
        if not sha or path in changed_paths or is_test_path(path):
            continue
        if not detect_language(path, include_docs=False):
            continue
        candidates.setdefault(sha, []).append(path)
        if len(candidates) >= 20:
            break

    for sha, data in history.iter_blobs(candidates):
        if b"\0" in data:
            continue
        text = data.decode("utf-8", "replace")
        for path in candidates[sha]:
            language = detect_language(path, include_docs=False)
            if not language:
                continue
            parsed = parser.parse_file(path, text, language)
            for definition in parsed.walk():
                name = definition.name
                if (
                    len(name) >= 6
                    and not name.startswith("_")
                    and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]+", name)
                    and name not in diff_text
                ):
                    return name
    return None


def _select_rows(per_repo: int) -> list[dict[str, object]]:
    """Take the first ``per_repo`` PRs from each of the 6 saved merged-PR corpora."""
    all_rows = json.loads(DEV_AUDIT.read_text(encoding="utf-8")) + json.loads(
        FRESH_AUDIT.read_text(encoding="utf-8")
    )
    by_repo: dict[str, list[dict[str, object]]] = defaultdict(list)
    for row in all_rows:
        if len(by_repo[row["repo"]]) < per_repo:
            by_repo[row["repo"]].append(row)
    return [row for repo in sorted(by_repo) for row in by_repo[repo]]


def run(rows: list[dict[str, object]]) -> list[PlantedCase]:
    parser = TreeSitterParser()
    results: list[PlantedCase] = []
    by_repo: dict[str, list[dict[str, object]]] = defaultdict(list)
    for row in rows:
        by_repo[str(row["repo"])].append(row)

    with tempfile.TemporaryDirectory() as tmp:
        for repo, cases in sorted(by_repo.items()):
            root = Path(tmp) / repo.split("/")[1]
            root.mkdir()
            _git(root, "init", "-q")
            commits = sorted({str(row[key]) for row in cases for key in ("base", "head")})
            _git(root, "fetch", "-q", "--no-tags", f"https://github.com/{repo}.git", *commits)

            for idx, row in enumerate(cases):
                base = str(row["base"])
                head = str(row["head"])
                url = str(row["url"])
                description = str(row["description"])
                _git(root, "update-ref", "--no-deref", "HEAD", head)

                history = History(root)
                changes = pr_changes(root, base)
                changed_paths = {
                    p for change in changes for p in (change.old_path, change.new_path) if p
                }
                has_tests = any(is_test_path(p) and not is_doc_path(p) for p in changed_paths)
                has_docs = any(is_doc_path(p) for p in changed_paths)
                diff_text = subprocess.check_output(
                    ["git", "-C", str(root), "diff", f"{base}...{head}"],
                    text=True,
                    errors="replace",
                )

                baseline = check_pr(root, base, description).warnings

                missing_claim = _MISSING_CLAIMS[idx % len(_MISSING_CLAIMS)]
                planted: list[tuple[str, str, str]] = [
                    ("missing", "nonexistent_helper", missing_claim)
                ]
                untouched = _pick_untouched_symbol(history, changed_paths, diff_text, parser)
                if untouched:
                    untouched_claim = _UNTOUCHED_CLAIMS[idx % len(_UNTOUCHED_CLAIMS)].format(
                        name=untouched
                    )
                    planted.append(("untouched", untouched, untouched_claim))
                if not has_tests:
                    planted.append(("no_tests", "tests", _TEST_CLAIMS[idx % len(_TEST_CLAIMS)]))
                if not has_docs:
                    planted.append(("no_docs", "docs", _DOC_CLAIMS[idx % len(_DOC_CLAIMS)]))

                for kind, subject, claim in planted:
                    mutated = f"{description}\n\n{claim}" if description.strip() else claim
                    warnings = check_pr(root, base, mutated).warnings
                    caught = match_planted_warning(baseline, warnings, kind, subject, claim)
                    results.append(PlantedCase(repo, url, kind, subject, claim, caught))

            print(f"{repo}: {len(cases)} PRs evaluated", flush=True)
    return results


def _format_report(results: list[PlantedCase], pr_count: int) -> str:
    by_kind: dict[str, list[PlantedCase]] = defaultdict(list)
    by_repo: dict[str, list[PlantedCase]] = defaultdict(list)
    for case in results:
        by_kind[case.kind].append(case)
        by_repo[case.repo].append(case)

    total_caught = sum(c.caught for c in results)
    total = len(results)
    lines = [
        "# Planted-mismatch recall evaluation for #24",
        "",
        f"Evaluated **{pr_count} merged PRs** ({PER_REPO} from each of 6 repositories) with",
        "deliberately wrong claims planted one at a time into the real PR description.",
        "",
        f"**Overall recall: {total_caught}/{total} = {total_caught / total:.1%}**",
        "",
        "## By mismatch kind",
        "",
        "| Kind | Planted | Caught | Recall |",
        "| --- | ---: | ---: | ---: |",
    ]
    for kind in ("missing", "untouched", "no_tests", "no_docs"):
        cases = by_kind[kind]
        if not cases:
            continue
        caught = sum(c.caught for c in cases)
        lines.append(f"| `{kind}` | {len(cases)} | {caught} | {caught / len(cases):.1%} |")

    lines += [
        "",
        "## By repository",
        "",
        "| Repository | Planted | Caught | Recall |",
        "| --- | ---: | ---: | ---: |",
    ]
    for repo in sorted(by_repo):
        cases = by_repo[repo]
        caught = sum(c.caught for c in cases)
        lines.append(f"| {repo} | {len(cases)} | {caught} | {caught / len(cases):.1%} |")

    missed = [c for c in results if not c.caught]
    lines += ["", "## Missed planted claims", ""]
    if not missed:
        lines.append("None — every planted mismatch was caught.")
    else:
        for case in missed:
            lines.append(f"- {case.url} (`{case.kind}`, `{case.subject}`): {case.claim}")

    lines += [
        "",
        "## Reproduce",
        "",
        "```sh",
        "uv run python -m tests.eval.check_pr_planted",
        "uv run python -m tests.eval.check_pr_planted --write-report",
        "```",
        "",
    ]
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write-report", action="store_true")
    args = parser.parse_args()
    rows = _select_rows(PER_REPO)
    results = run(rows)
    report = _format_report(results, len(rows))
    if args.write_report:
        REPORT.write_text(report, encoding="utf-8")
    print()
    print(report)


if __name__ == "__main__":
    main()
