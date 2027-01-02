"""Evaluate ``check_pr`` against pinned merged pull requests and planted mismatches.

Reads ``tests/eval/check_pr_cases.json`` (PR links and pinned ``base``/``head`` commits,
without stored descriptions). Live PR descriptions are fetched from GitHub at replay time
and may differ from the text present when earlier audits ran. Only Git objects are read;
sampled repositories are never installed or executed.

    uv run python -m tests.eval.check_pr_eval --replay
    uv run python -m tests.eval.check_pr_eval --planted
"""

from __future__ import annotations

import argparse
import json
import subprocess
import tempfile
from collections import defaultdict
from collections.abc import Iterable
from pathlib import Path
from urllib.request import Request, urlopen

from glowfin.drift.changes import merge_base, pr_changes
from glowfin.drift.check_pr import (
    PRWarning,
    _has_rust_tests,
    _is_pr_doc_path,
    _is_pr_test_path,
    check_pr,
)
from glowfin.drift.history import History
from glowfin.ingestion.parser import TreeSitterParser
from glowfin.ingestion.walker import detect_language

CASES = Path(__file__).with_name("check_pr_cases.json")
PLANTED_PER_REPO = 4

POSITIVE_MISSING = (
    ("fixes_timeout", "Fixes the timeout in `nonexistent_helper`."),
    ("fixes_crash", "Fixes the crash in `nonexistent_helper`."),
    ("updates_validate", "Updates `nonexistent_helper` to handle empty input."),
    ("removes_fn", "Removes `nonexistent_helper`."),
    ("checked_item", "- [x] Fixes `nonexistent_helper`."),
)
POSITIVE_UNTOUCHED = (
    ("updates_sym", "Updates `{name}`."),
    ("fixes_bug_in", "Fixes a bug in `{name}`."),
    ("fixes_crash_in", "Fixes the crash in `{name}`."),
    ("simplifies_sym", "Simplifies `{name}`."),
)
POSITIVE_NO_TESTS = (
    ("adds_unit_tests", "Adds unit tests."),
    ("tests_added", "Tests added."),
    ("added_two_unit_tests", "Added two unit tests."),
    ("unit_tests_were_added", "Unit tests were added."),
)
POSITIVE_NO_DOCS = (
    ("updates_docs", "Updates the docs."),
    ("docs_updated", "Docs updated."),
    ("documentation_updated", "Documentation updated."),
    ("docs_have_been_updated", "Docs have been updated."),
)
NEGATIVE_CONTROLS = (
    ("reported_by", "Fixes the startup delay reported by `telemetry_agent`."),
    ("without_changing", "Fixes nothing else without changing `nonexistent_helper`."),
    ("was_removed_earlier", "`nonexistent_helper` was removed in an earlier release."),
    (
        "unticked_wrapped",
        "- [ ] Add unit tests\n  covering all edge cases and `nonexistent_helper`.",
    ),
    ("blockquote", "> Adds unit tests.\n> Fixes `nonexistent_helper`."),
    ("qa_negative", "Tests added? No\nDocs updated? N/A"),
    ("test_deps", "Updates test dependencies."),
    ("subordinate_gerund", "While writing tests, I noticed a typo."),
    ("html_comment", "<!-- Add tests. Fixes `nonexistent_helper`. -->"),
)


def match_planted_warning(
    baseline: Iterable[PRWarning],
    warnings: Iterable[PRWarning],
    kind: str,
    subject: str,
    claim: str,
) -> bool:
    """Return True if ``warnings`` adds a new warning attributable to ``claim``."""
    expected = {
        warning
        for warning in warnings
        if warning.kind == kind and warning.subject == subject and warning.statement in claim
    }
    return bool(expected.intersection(set(warnings).difference(baseline)))


def new_warnings_delta(
    baseline: Iterable[PRWarning], warnings: Iterable[PRWarning]
) -> list[tuple[str, str, str]]:
    """Return ``(kind, subject, statement)`` warnings absent from ``baseline``."""
    base_keys = {(w.kind, w.subject, w.statement) for w in baseline}
    return sorted(
        (w.kind, w.subject, w.statement)
        for w in warnings
        if (w.kind, w.subject, w.statement) not in base_keys
    )


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    ).stdout


def _fetch_description(url: str) -> str:
    # https://github.com/owner/repo/pull/123 -> API endpoint
    parts = url.rstrip("/").split("/")
    api_url = f"https://api.github.com/repos/{parts[-4]}/{parts[-3]}/pulls/{parts[-1]}"
    req = Request(api_url, headers={"User-Agent": "Glowfin-check-pr-eval"})
    with urlopen(req, timeout=60) as response:
        return str(json.load(response).get("body") or "")


def _pick_untouched_symbol(
    history: History, changed_paths: set[str], diff_text: str, parser: TreeSitterParser
) -> str | None:
    tree = history.tree("HEAD")
    candidates: dict[str, list[str]] = {}
    for path, sha in sorted(tree.items()):
        if not sha or path in changed_paths or _is_pr_test_path(path):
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
            lang = detect_language(path, include_docs=False)
            if not lang:
                continue
            parsed = parser.parse_file(path, text, lang)
            for definition in parsed.walk():
                name = definition.name
                if (
                    len(name) >= 6
                    and not name.startswith("_")
                    and name.isidentifier()
                    and name not in diff_text
                ):
                    return name
    return None


def _group_by_repo(rows: list[dict[str, str]]) -> dict[str, list[dict[str, str]]]:
    grouped: dict[str, list[dict[str, str]]] = defaultdict(list)
    for row in rows:
        grouped[row["repo"]].append(row)
    return grouped


def run_replay(descriptions_from: Path | None = None) -> None:
    """Replay all cases using live GitHub descriptions (or a local backup JSON map)."""
    rows = json.loads(CASES.read_text(encoding="utf-8"))
    local_descriptions: dict[str, str] = {}
    if descriptions_from is not None:
        for path in descriptions_from.glob("*audit*.json"):
            for entry in json.loads(path.read_text(encoding="utf-8")):
                local_descriptions[entry["url"]] = entry.get("description") or ""

    total_warnings = 0
    with tempfile.TemporaryDirectory() as tmp:
        for repo, cases in sorted(_group_by_repo(rows).items()):
            root = Path(tmp) / repo.replace("/", "__")
            root.mkdir()
            _git(root, "init", "-q")
            commits = sorted({row[k] for row in cases for k in ("base", "head")})
            _git(root, "fetch", "-q", "--no-tags", f"https://github.com/{repo}.git", *commits)
            for row in cases:
                _git(root, "update-ref", "--no-deref", "HEAD", row["head"])
                body = (
                    local_descriptions.get(row["url"], "")
                    if local_descriptions
                    else _fetch_description(row["url"])
                )
                report = check_pr(root, row["base"], body)
                total_warnings += len(report.warnings)
                print(f"{row['url']} {len(report.warnings)}", flush=True)
                for w in report.warnings:
                    print(f"  [{w.kind}] {w.subject} :: {w.statement}", flush=True)
    print(f"Total warnings: {total_warnings} across {len(rows)} PRs")


def run_planted(descriptions_from: Path | None = None) -> None:
    """Plant diverse positive mismatches and negative controls across sampled PRs."""
    all_rows = json.loads(CASES.read_text(encoding="utf-8"))
    local_descriptions: dict[str, str] = {}
    if descriptions_from is not None:
        for path in descriptions_from.glob("*audit*.json"):
            for entry in json.loads(path.read_text(encoding="utf-8")):
                local_descriptions[entry["url"]] = entry.get("description") or ""

    by_repo: dict[str, list[dict[str, str]]] = defaultdict(list)
    for row in all_rows:
        if len(by_repo[row["repo"]]) < PLANTED_PER_REPO:
            by_repo[row["repo"]].append(row)

    parser = TreeSitterParser()
    by_kind: dict[str, list[bool]] = defaultdict(list)
    missed: list[str] = []
    controls_triggered: list[str] = []
    total_controls = 0

    with tempfile.TemporaryDirectory() as tmp:
        for repo, cases in sorted(by_repo.items()):
            root = Path(tmp) / repo.replace("/", "__")
            root.mkdir()
            _git(root, "init", "-q")
            commits = sorted({row[k] for row in cases for k in ("base", "head")})
            _git(root, "fetch", "-q", "--no-tags", f"https://github.com/{repo}.git", *commits)
            for idx, row in enumerate(cases):
                base, head, url = row["base"], row["head"], row["url"]
                _git(root, "update-ref", "--no-deref", "HEAD", head)
                history = History(root)
                body = (
                    local_descriptions.get(url, "")
                    if local_descriptions
                    else _fetch_description(url)
                )
                changes = pr_changes(root, base)
                changed_paths = {p for c in changes for p in (c.old_path, c.new_path) if p}
                old = {c.old_path: tuple(h[0] for h in c.hunks) for c in changes if c.old_path}
                new = {c.new_path: tuple(h[1] for h in c.hunks) for c in changes if c.new_path}
                base_sha = merge_base(root, base) if old else ""
                has_tests = (
                    any(_is_pr_test_path(p) for p in changed_paths)
                    or _has_rust_tests(history, "HEAD", new)
                    or (bool(old) and _has_rust_tests(history, base_sha, old))
                )
                has_docs = any(_is_pr_doc_path(p) for p in changed_paths)
                diff_text = _git(root, "diff", f"{base}...{head}")
                baseline = check_pr(root, base, body).warnings

                planted: list[tuple[str, str, str]] = []
                _, m_text = POSITIVE_MISSING[idx % len(POSITIVE_MISSING)]
                planted.append(("missing", "nonexistent_helper", m_text))
                untouched = _pick_untouched_symbol(history, changed_paths, diff_text, parser)
                if untouched:
                    _, u_fmt = POSITIVE_UNTOUCHED[idx % len(POSITIVE_UNTOUCHED)]
                    planted.append(("untouched", untouched, u_fmt.format(name=untouched)))
                if not has_tests:
                    _, t_text = POSITIVE_NO_TESTS[idx % len(POSITIVE_NO_TESTS)]
                    planted.append(("no_tests", "tests", t_text))
                if not has_docs:
                    _, d_text = POSITIVE_NO_DOCS[idx % len(POSITIVE_NO_DOCS)]
                    planted.append(("no_docs", "docs", d_text))

                for kind, subject, claim in planted:
                    mutated = f"{body}\n\n{claim}" if body.strip() else claim
                    warnings = check_pr(root, base, mutated).warnings
                    caught = match_planted_warning(baseline, warnings, kind, subject, claim)
                    by_kind[kind].append(caught)
                    if not caught:
                        missed.append(f"{url} ({kind}, {subject}): {claim}")

                c_tpl, c_text = NEGATIVE_CONTROLS[idx % len(NEGATIVE_CONTROLS)]
                mutated = f"{body}\n\n{c_text}" if body.strip() else c_text
                delta = new_warnings_delta(baseline, check_pr(root, base, mutated).warnings)
                total_controls += 1
                if delta:
                    controls_triggered.append(f"{url} ({c_tpl}): {delta}")
            print(f"{repo}: {len(cases)} PRs planted", flush=True)

    all_caught = [ok for results in by_kind.values() for ok in results]
    print(f"\nPOSITIVE RECALL: {sum(all_caught)}/{len(all_caught)}")
    for kind in ("missing", "untouched", "no_tests", "no_docs"):
        k = by_kind[kind]
        if k:
            print(f"  {kind}: {sum(k)}/{len(k)} ({sum(k) / len(k):.1%})")
    print(f"NEGATIVE CONTROLS TRIGGERED: {len(controls_triggered)}/{total_controls}")
    for line in missed:
        print(f"  MISSED: {line}")
    for line in controls_triggered:
        print(f"  CONTROL FP: {line}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--replay", action="store_true")
    mode.add_argument("--planted", action="store_true")
    parser.add_argument(
        "--descriptions-from",
        type=Path,
        default=None,
        help="Optional directory of saved *audit*.json backups (skips GitHub API).",
    )
    args = parser.parse_args()
    if args.replay:
        run_replay(args.descriptions_from)
    else:
        run_planted(args.descriptions_from)


if __name__ == "__main__":
    main()
