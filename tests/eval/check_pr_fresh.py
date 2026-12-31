"""Collect and evaluate a fresh corpus of 54 merged PRs from three distinct repositories.

Run from the repository root with:
    uv run python -m tests.eval.check_pr_fresh --select
    uv run python -m tests.eval.check_pr_fresh --score

Only Git objects are read; the sampled repositories are never installed or executed.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import tempfile
from dataclasses import asdict
from pathlib import Path
from urllib.request import Request, urlopen

from glowfin.drift.check_pr import check_pr

DATA = Path(__file__).with_name("check_pr_fresh_audit.json")
REPOS = ("psf/requests", "pytest-dev/pytest", "pydantic/pydantic")
PER_REPO = 18


def select(repo: str) -> list[dict[str, object]]:
    url = (
        f"https://api.github.com/repos/{repo}/pulls"
        "?state=closed&sort=updated&direction=desc&per_page=100"
    )
    merged: list[dict[str, object]] = []
    page = 1
    while len(merged) < PER_REPO:
        request = Request(f"{url}&page={page}", headers={"User-Agent": "Glowfin-evaluation"})
        with urlopen(request, timeout=60) as response:
            pulls = json.load(response)
        if not pulls:
            raise ValueError(f"Insufficient merged PRs for {repo}")
        merged.extend(p for p in pulls if p["merged_at"])
        page += 1
    return [
        {
            "repo": repo,
            "url": p["html_url"],
            "base": p["base"]["sha"],
            "head": p["head"]["sha"],
            "merged_at": p["merged_at"],
            "description": p["body"] or "",
        }
        for p in merged[:PER_REPO]
    ]


def git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), *args], check=True, stdout=subprocess.DEVNULL)


def evaluate(rows: list[dict[str, object]], selecting: bool, compare: bool = False) -> None:
    total_warnings = 0
    with tempfile.TemporaryDirectory() as tmp:
        for repo in REPOS:
            root = Path(tmp) / repo.split("/")[1]
            root.mkdir()
            git(root, "init", "-q")
            cases = [row for row in rows if row["repo"] == repo]
            commits = sorted({str(row[key]) for row in cases for key in ("base", "head")})
            git(root, "fetch", "-q", "--no-tags", f"https://github.com/{repo}.git", *commits)
            for row in cases:
                git(root, "update-ref", "--no-deref", "HEAD", str(row["head"]))
                result = check_pr(root, str(row["base"]), str(row["description"]))
                warnings = [asdict(w) for w in result.warnings]
                total_warnings += len(warnings)
                if selecting:
                    row["warnings"] = [dict(w, verdict=None, evidence=None) for w in warnings]
                    row["unmentioned_files"] = list(result.unmentioned_files)
                    if warnings:
                        patch = subprocess.check_output(
                            ["git", "-C", str(root), "diff", f"{row['base']}...{row['head']}"]
                        )
                        folder = Path(tempfile.gettempdir()) / "glowfin-fresh-review"
                        folder.mkdir(exist_ok=True)
                        pr_num = str(row["url"]).rsplit("/", 1)[-1]
                        (folder / f"{root.name}-{pr_num}.diff").write_bytes(patch)
                elif compare:
                    if warnings:
                        for w in warnings:
                            stmt = str(w["statement"]).replace("\r", " ").replace("\n", " ")[:120]
                            print(f"  [{w['kind']}] {w['subject']} :: {stmt}", flush=True)
                elif warnings != [
                    {k: w[k] for k in ("kind", "subject", "statement")} for w in row["warnings"]  # type: ignore[attr-defined]
                ]:
                    raise ValueError(f"Result changed for {row['url']}")
                print(f"{row['url']} {len(warnings)}", flush=True)
    print(f"Total warnings: {total_warnings} across {len(rows)} PRs")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--select", action="store_true")
    mode.add_argument("--score", action="store_true")
    mode.add_argument("--compare", action="store_true")
    args = parser.parse_args()
    if args.select:
        if DATA.exists():
            parser.error("Fresh audit already exists")
        rows = [r for repo in REPOS for r in select(repo)]
        evaluate(rows, selecting=True)
        DATA.write_text(json.dumps(rows, indent=2) + "\n", encoding="utf-8")
        return
    rows = json.loads(DATA.read_text(encoding="utf-8"))
    if args.compare:
        evaluate(rows, selecting=False, compare=True)
        return
    if not args.score:
        evaluate(rows, selecting=False)
    flags = [w for r in rows for w in r["warnings"]]
    correct = sum(w.get("verdict") == "true_positive" for w in flags)
    false = sum(w.get("verdict") == "false_positive" for w in flags)
    pending = len(flags) - correct - false
    print(f"{len(rows)} PRs, {correct} true positives, {false} false positives, {pending} pending")
    print(
        f"Precision: {correct / len(flags):.3f}"
        if flags and not pending
        else "Precision pending or undefined"
    )


if __name__ == "__main__":
    main()
