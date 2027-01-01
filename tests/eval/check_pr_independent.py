"""Independent evaluation of ``check_pr`` across 8 previously unused repositories.

Collects 16 systematically selected merged PRs from each repository (128 total) across
7 languages (Rust, Go, JavaScript, TypeScript, Python, C, C++):

- Measures wall-clock runtime per PR and separately profiles ``_words_in_tree()``.
- Saves every emitted warning with the pinned PR description, commit IDs, and diff summary.
- Runs a separate planted-mismatch evaluation on 56 PRs (7 per repository) using diverse
  positive mismatch sentences and negative/contextual control sentences.

Does not modify ``src/``; ``_words_in_tree`` is wrapped locally only for timing.

    uv run python -m tests.eval.check_pr_independent --select
    uv run python -m tests.eval.check_pr_independent --planted
"""

from __future__ import annotations

import argparse
import json
import statistics
import subprocess
import tempfile
import time
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import asdict
from pathlib import Path
from urllib.request import Request, urlopen

import glowfin.drift.check_pr as check_pr_mod
from glowfin.drift.changes import merge_base, pr_changes
from glowfin.drift.check_pr import PRWarning, _has_rust_tests, check_pr
from glowfin.drift.docset import is_doc_path
from glowfin.drift.history import History
from glowfin.ingestion.parser import TreeSitterParser
from glowfin.ingestion.walker import detect_language
from glowfin.retrieval.router import is_test_path
from tests.eval.check_pr_planted import match_planted_warning

EVAL_DIR = Path(__file__).parent
AUDIT_DATA = EVAL_DIR / "check_pr_independent_audit.json"
PLANTED_DATA = EVAL_DIR / "check_pr_independent_planted.json"

REPOS: tuple[tuple[str, str], ...] = (
    ("BurntSushi/ripgrep", "Rust"),
    ("sharkdp/fd", "Rust"),
    ("spf13/cobra", "Go"),
    ("expressjs/express", "JavaScript"),
    ("colinhacks/zod", "TypeScript"),
    ("httpie/cli", "Python"),
    ("jqlang/jq", "C"),
    ("nlohmann/json", "C++"),
)
PER_REPO = 16
PLANTED_PER_REPO = 7

POSITIVE_MISSING = (
    ("fixes_timeout", "Fixes the timeout in `nonexistent_helper`."),
    ("updates_validate", "Updates `nonexistent_helper` to handle empty input."),
    ("removes_fn", "Removes `nonexistent_helper`."),
    ("refactors_fn", "Refactors `nonexistent_helper` for clarity."),
    ("checked_item", "- [x] Fixes `nonexistent_helper`."),
    ("renames_fn", "This PR renames `nonexistent_helper` to `other_missing_helper`."),
)
POSITIVE_UNTOUCHED = (
    ("updates_sym", "Updates `{name}`."),
    ("fixes_bug_in", "Fixes a bug in `{name}`."),
    ("simplifies_sym", "Simplifies `{name}`."),
    ("refactors_sym", "Refactors `{name}`."),
    ("this_pr_updates", "This PR updates `{name}`."),
)
POSITIVE_NO_TESTS = (
    ("adds_unit_tests", "Adds unit tests."),
    ("tests_added", "Tests added."),
    ("added_two_unit_tests", "Added two unit tests."),
    ("unit_tests_were_added", "Unit tests were added."),
    ("added_3_regression_tests", "Added 3 regression tests."),
    ("integration_tests_updated", "Integration tests updated."),
)
POSITIVE_NO_DOCS = (
    ("updates_docs", "Updates the docs."),
    ("docs_updated", "Docs updated."),
    ("documentation_updated", "Documentation updated."),
    ("docs_have_been_updated", "Docs have been updated."),
    ("updated_readme", "Updated the README."),
    ("adds_documentation", "Adds documentation."),
)
NEGATIVE_CONTROLS = (
    ("without_changing", "Fixes nothing else without changing `nonexistent_helper`."),
    ("was_removed_earlier", "`nonexistent_helper` was removed in an earlier release."),
    (
        "unticked_checklist",
        "- [ ] Add tests later.\n- [ ] Update docs.\n- [ ] Fix `nonexistent_helper`.",
    ),
    ("tests_passed_no_docs", "Tests passed locally. No docs changed."),
    ("did_not_add_future", "I did not add tests. We will update the docs in a follow-up PR."),
    ("tests_were_not_added", "Tests were not added for this change."),
    ("historical_context", "See `nonexistent_helper` for historical context."),
    ("html_comment", "<!-- Add tests. Fixes `nonexistent_helper`. -->"),
)


def _select_repo(repo: str, language: str) -> list[dict[str, object]]:
    url = (
        f"https://api.github.com/repos/{repo}/pulls"
        "?state=closed&sort=updated&direction=desc&per_page=100"
    )
    merged: list[dict[str, object]] = []
    page = 1
    while len(merged) < PER_REPO:
        req = Request(f"{url}&page={page}", headers={"User-Agent": "Glowfin-independent-eval"})
        with urlopen(req, timeout=60) as response:
            pulls = json.load(response)
        if not pulls:
            raise ValueError(f"Insufficient merged PRs for {repo}")
        merged.extend(p for p in pulls if p["merged_at"])
        page += 1
    return [
        {
            "repo": repo,
            "language": language,
            "number": p["number"],
            "url": p["html_url"],
            "base": p["base"]["sha"],
            "head": p["head"]["sha"],
            "merged_at": p["merged_at"],
            "description": p["body"] or "",
        }
        for p in merged[:PER_REPO]
    ]


def _git(root: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    return result.stdout


def _pick_untouched_symbol(
    history: History, changed_paths: set[str], diff_text: str, parser: TreeSitterParser
) -> str | None:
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


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, int(round((pct / 100.0) * (len(ordered) - 1))))
    return ordered[idx]


def run_select() -> None:
    if AUDIT_DATA.exists():
        raise SystemExit(f"{AUDIT_DATA} already exists; refusing to overwrite frozen audit.")

    rows = [row for repo, lang in REPOS for row in _select_repo(repo, lang)]
    orig_words_in_tree = check_pr_mod._words_in_tree
    scan_stats: dict[str, float | int] = {"calls": 0, "ms": 0.0, "candidates": 0}

    def timed_words_in_tree(history: History, rev: str, wanted: set[str]) -> set[str]:
        t0 = time.perf_counter()
        out = orig_words_in_tree(history, rev, wanted)
        scan_stats["calls"] = int(scan_stats["calls"]) + 1
        scan_stats["ms"] = float(scan_stats["ms"]) + (time.perf_counter() - t0) * 1000.0
        scan_stats["candidates"] = int(scan_stats["candidates"]) + len(wanted)
        return out

    check_pr_mod._words_in_tree = timed_words_in_tree
    diff_dir = Path(tempfile.gettempdir()) / "glowfin-independent-review"
    diff_dir.mkdir(exist_ok=True)

    try:
        with tempfile.TemporaryDirectory() as tmp:
            for repo, _lang in REPOS:
                root = Path(tmp) / repo.replace("/", "__")
                root.mkdir()
                _git(root, "init", "-q")
                cases = [row for row in rows if row["repo"] == repo]
                commits = sorted({str(row[k]) for row in cases for k in ("base", "head")})
                _git(root, "fetch", "-q", "--no-tags", f"https://github.com/{repo}.git", *commits)
                for row in cases:
                    base = str(row["base"])
                    head = str(row["head"])
                    _git(root, "update-ref", "--no-deref", "HEAD", head)
                    scan_stats["calls"] = 0
                    scan_stats["ms"] = 0.0
                    scan_stats["candidates"] = 0
                    t0 = time.perf_counter()
                    error = None
                    try:
                        report = check_pr(root, base, str(row["description"]))
                    except Exception as exc:
                        error = f"{type(exc).__name__}: {exc}"
                        report = None
                    total_ms = (time.perf_counter() - t0) * 1000.0

                    row["error"] = error
                    row["total_ms"] = round(total_ms, 2)
                    row["word_scan_calls"] = int(scan_stats["calls"])
                    row["word_scan_ms"] = round(float(scan_stats["ms"]), 2)
                    row["word_scan_candidates"] = int(scan_stats["candidates"])

                    if report is not None:
                        warnings = [asdict(w) for w in report.warnings]
                        row["warnings"] = [dict(w, verdict=None, evidence=None) for w in warnings]
                        row["unmentioned_files"] = list(report.unmentioned_files)
                        if warnings:
                            stat = _git(root, "diff", "--stat", f"{base}...{head}")
                            patch = _git(root, "diff", f"{base}...{head}")
                            row["diff_stat"] = stat
                            (
                                diff_dir / f"{repo.replace('/', '__')}-{row['number']}.diff"
                            ).write_text(patch, encoding="utf-8", errors="replace")
                    else:
                        row["warnings"] = []
                        row["unmentioned_files"] = []

                    print(
                        f"{row['url']} warnings={len(row['warnings'])} "
                        f"total={row['total_ms']:.1f}ms scan={row['word_scan_ms']:.1f}ms "
                        f"calls={row['word_scan_calls']}" + (f" ERROR={error}" if error else ""),
                        flush=True,
                    )
    finally:
        check_pr_mod._words_in_tree = orig_words_in_tree

    AUDIT_DATA.write_text(json.dumps(rows, indent=2) + "\n", encoding="utf-8")

    all_ms = [float(r["total_ms"]) for r in rows]
    scan_rows = [r for r in rows if int(r["word_scan_calls"]) > 0]
    noscan_rows = [r for r in rows if int(r["word_scan_calls"]) == 0]
    total_warnings = sum(len(r["warnings"]) for r in rows)
    total_errors = sum(1 for r in rows if r["error"])
    print(f"\nSUMMARY: {len(rows)} PRs, {total_warnings} warnings, {total_errors} errors")
    print(
        f"Runtime all: min={min(all_ms):.1f}ms median={statistics.median(all_ms):.1f}ms "
        f"mean={statistics.mean(all_ms):.1f}ms p95={_percentile(all_ms, 95):.1f}ms "
        f"max={max(all_ms):.1f}ms"
    )
    if scan_rows:
        s_total = [float(r["total_ms"]) for r in scan_rows]
        s_only = [float(r["word_scan_ms"]) for r in scan_rows]
        print(
            f"Word-scan PRs ({len(scan_rows)}): total median={statistics.median(s_total):.1f}ms "
            f"max={max(s_total):.1f}ms | scan-only median={statistics.median(s_only):.1f}ms "
            f"mean={statistics.mean(s_only):.1f}ms max={max(s_only):.1f}ms"
        )
    if noscan_rows:
        ns_total = [float(r["total_ms"]) for r in noscan_rows]
        print(
            f"Non-scan PRs ({len(noscan_rows)}): total median={statistics.median(ns_total):.1f}ms "
            f"mean={statistics.mean(ns_total):.1f}ms max={max(ns_total):.1f}ms"
        )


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


def run_planted(output_path: Path = PLANTED_DATA) -> None:
    if not AUDIT_DATA.exists():
        raise SystemExit(f"Run --select first to create {AUDIT_DATA}")

    all_rows = json.loads(AUDIT_DATA.read_text(encoding="utf-8"))
    by_repo: dict[str, list[dict[str, object]]] = defaultdict(list)
    for row in all_rows:
        if len(by_repo[str(row["repo"])]) < PLANTED_PER_REPO and not row.get("error"):
            by_repo[str(row["repo"])].append(row)

    parser = TreeSitterParser()
    positives: list[dict[str, object]] = []
    controls: list[dict[str, object]] = []

    with tempfile.TemporaryDirectory() as tmp:
        for repo, _lang in REPOS:
            cases = by_repo[repo]
            root = Path(tmp) / repo.replace("/", "__")
            root.mkdir()
            _git(root, "init", "-q")
            commits = sorted({str(row[k]) for row in cases for k in ("base", "head")})
            _git(root, "fetch", "-q", "--no-tags", f"https://github.com/{repo}.git", *commits)

            for idx, row in enumerate(cases):
                base = str(row["base"])
                head = str(row["head"])
                url = str(row["url"])
                description = str(row["description"])
                _git(root, "update-ref", "--no-deref", "HEAD", head)

                history = History(root)
                changes = pr_changes(root, base)
                changed_paths = {p for c in changes for p in (c.old_path, c.new_path) if p}
                old = {c.old_path: tuple(h[0] for h in c.hunks) for c in changes if c.old_path}
                new = {c.new_path: tuple(h[1] for h in c.hunks) for c in changes if c.new_path}
                base_sha = merge_base(root, base) if old else ""
                has_tests = (
                    any(is_test_path(p) and not is_doc_path(p) for p in changed_paths)
                    or _has_rust_tests(history, "HEAD", new)
                    or (bool(old) and _has_rust_tests(history, base_sha, old))
                )
                has_docs = any(is_doc_path(p) for p in changed_paths)
                diff_text = _git(root, "diff", f"{base}...{head}")

                baseline = check_pr(root, base, description).warnings

                cases_to_run: list[tuple[str, str, str, str]] = []
                m_tpl, m_text = POSITIVE_MISSING[idx % len(POSITIVE_MISSING)]
                cases_to_run.append(("missing", m_tpl, "nonexistent_helper", m_text))

                untouched = _pick_untouched_symbol(history, changed_paths, diff_text, parser)
                if untouched:
                    u_tpl, u_fmt = POSITIVE_UNTOUCHED[idx % len(POSITIVE_UNTOUCHED)]
                    cases_to_run.append(
                        ("untouched", u_tpl, untouched, u_fmt.format(name=untouched))
                    )

                if not has_tests:
                    t_tpl, t_text = POSITIVE_NO_TESTS[idx % len(POSITIVE_NO_TESTS)]
                    cases_to_run.append(("no_tests", t_tpl, "tests", t_text))

                if not has_docs:
                    d_tpl, d_text = POSITIVE_NO_DOCS[idx % len(POSITIVE_NO_DOCS)]
                    cases_to_run.append(("no_docs", d_tpl, "docs", d_text))

                for kind, tpl, subject, claim in cases_to_run:
                    mutated = f"{description}\n\n{claim}" if description.strip() else claim
                    warnings = check_pr(root, base, mutated).warnings
                    caught = match_planted_warning(baseline, warnings, kind, subject, claim)
                    baseline_collision = any(
                        b.kind == kind and b.subject == subject for b in baseline
                    )
                    positives.append(
                        {
                            "repo": repo,
                            "url": url,
                            "kind": kind,
                            "template": tpl,
                            "subject": subject,
                            "claim": claim,
                            "caught": caught,
                            "baseline_collision": baseline_collision,
                        }
                    )

                c_tpl, c_text = NEGATIVE_CONTROLS[idx % len(NEGATIVE_CONTROLS)]
                mutated = f"{description}\n\n{c_text}" if description.strip() else c_text
                warnings = check_pr(root, base, mutated).warnings
                new_warnings = new_warnings_delta(baseline, warnings)
                controls.append(
                    {
                        "repo": repo,
                        "url": url,
                        "template": c_tpl,
                        "claim": c_text,
                        "new_warnings": new_warnings,
                        "triggered": bool(new_warnings),
                    }
                )
            print(f"{repo}: {len(cases)} PRs planted", flush=True)

    output = {"positives": positives, "controls": controls}
    output_path.write_text(json.dumps(output, indent=2) + "\n", encoding="utf-8")

    pos_caught = sum(bool(p["caught"]) for p in positives)
    ctrl_triggered = sum(bool(c["triggered"]) for c in controls)
    print(f"\nPOSITIVE RECALL: {pos_caught}/{len(positives)} = {pos_caught / len(positives):.1%}")
    print(f"NEGATIVE CONTROLS TRIGGERED: {ctrl_triggered}/{len(controls)}")
    by_kind: dict[str, list[dict[str, object]]] = defaultdict(list)
    for p in positives:
        by_kind[str(p["kind"])].append(p)
    for kind in ("missing", "untouched", "no_tests", "no_docs"):
        k_rows = by_kind[kind]
        if k_rows:
            k_c = sum(bool(r["caught"]) for r in k_rows)
            print(f"  {kind}: {k_c}/{len(k_rows)} = {k_c / len(k_rows):.1%}")
    for p in positives:
        if not p["caught"]:
            print(f"  MISSED: {p['url']} ({p['kind']}, {p['template']}): {p['claim']}")
    for c in controls:
        if c["triggered"]:
            print(f"  CONTROL FP: {c['url']} ({c['template']}): {c['new_warnings']} | {c['claim']}")


def run_replay(output_path: Path) -> None:
    """Replay the frozen 128-PR audit without overwriting the original report or JSON."""
    if not AUDIT_DATA.exists():
        raise SystemExit(f"Run --select first to create {AUDIT_DATA}")

    rows = json.loads(AUDIT_DATA.read_text(encoding="utf-8"))
    out_rows: list[dict[str, object]] = []
    total_warnings = 0
    with tempfile.TemporaryDirectory() as tmp:
        for repo, _lang in REPOS:
            root = Path(tmp) / repo.replace("/", "__")
            root.mkdir()
            _git(root, "init", "-q")
            cases = [row for row in rows if row["repo"] == repo]
            commits = sorted({str(row[k]) for row in cases for k in ("base", "head")})
            _git(root, "fetch", "-q", "--no-tags", f"https://github.com/{repo}.git", *commits)
            for row in cases:
                _git(root, "update-ref", "--no-deref", "HEAD", str(row["head"]))
                report = check_pr(root, str(row["base"]), str(row["description"]))
                warnings = [asdict(w) for w in report.warnings]
                total_warnings += len(warnings)
                out_rows.append(
                    {
                        "repo": row["repo"],
                        "language": row["language"],
                        "number": row["number"],
                        "url": row["url"],
                        "base": row["base"],
                        "head": row["head"],
                        "warnings": warnings,
                    }
                )
                print(f"{row['url']} {len(warnings)}", flush=True)
                for w in warnings:
                    print(f"  [{w['kind']}] {w['subject']} :: {w['statement']}", flush=True)
    output_path.write_text(json.dumps(out_rows, indent=2) + "\n", encoding="utf-8")
    print(f"Total warnings: {total_warnings} across {len(out_rows)} PRs")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--select", action="store_true")
    mode.add_argument("--planted", action="store_true")
    mode.add_argument("--replay", action="store_true")
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args()
    if args.select:
        run_select()
    elif args.replay:
        out = args.out or (EVAL_DIR / "check_pr_independent_postfix.json")
        run_replay(out)
    else:
        out = args.out or PLANTED_DATA
        run_planted(out)


if __name__ == "__main__":
    main()
