"""Run from the repository root with python -m tests.eval.check_pr_realworld.

--select writes a new corpus (refuses to overwrite it). With no arguments the
script reruns the frozen corpus and checks every result against the saved run.
--score reports precision for the verdicts recorded alongside each warning.
Only Git objects are read; the sampled projects are never installed or run.
"""

import argparse
import json
import subprocess
import tempfile
from dataclasses import asdict
from pathlib import Path
from urllib.request import Request, urlopen

from glowfin.drift.check_pr import check_pr

DATA = Path(__file__).with_name("check_pr_audit.json")
REPOS = ("pallets/click", "pallets/flask", "pallets/jinja")


def select(repo):
    url = f"https://api.github.com/repos/{repo}/pulls?state=closed&sort=updated&direction=desc&per_page=100"
    merged = []
    page = 1
    while len(merged) < 17:
        request = Request(f"{url}&page={page}", headers={"User-Agent": "Glowfin-evaluation"})
        with urlopen(request, timeout=60) as response:
            pulls = json.load(response)
        if not pulls:
            raise ValueError(f"Insufficient merged PRs for {repo}")
        merged.extend(p for p in pulls if p["merged_at"])
        page += 1
    return [
        dict(
            repo=repo,
            url=p["html_url"],
            base=p["base"]["sha"],
            head=p["head"]["sha"],
            merged_at=p["merged_at"],
            description=p["body"] or "",
        )
        for p in merged[:17]
    ]


def git(root, *args):
    subprocess.run(["git", "-C", str(root), *args], check=True, stdout=subprocess.DEVNULL)


def evaluate(rows, selecting, compare=False):
    remaining = added = 0
    with tempfile.TemporaryDirectory() as tmp:
        for repo in REPOS:
            root = Path(tmp) / repo.split("/")[1]
            root.mkdir()
            git(root, "init", "-q")
            cases = [row for row in rows if row["repo"] == repo]
            commits = sorted({row[key] for row in cases for key in ("base", "head")})
            git(root, "fetch", "-q", "--no-tags", f"https://github.com/{repo}.git", *commits)
            for row in cases:
                git(root, "update-ref", "--no-deref", "HEAD", row["head"])
                result = check_pr(root, row["base"], row["description"])
                warnings = [asdict(w) for w in result.warnings]
                if selecting:
                    row["warnings"] = [dict(w, verdict=None, evidence=None) for w in warnings]
                    row["unmentioned_files"] = list(result.unmentioned_files)
                    if warnings:
                        patch = subprocess.check_output(
                            ["git", "-C", str(root), "diff", f"{row['base']}...{row['head']}"]
                        )
                        folder = Path(tempfile.gettempdir()) / "glowfin-pr-review"
                        folder.mkdir(exist_ok=True)
                        (folder / f"{root.name}-{row['url'].split('/')[-1]}.diff").write_bytes(
                            patch
                        )
                elif compare:
                    baseline = [
                        {k: w[k] for k in ("kind", "subject", "statement")} for w in row["warnings"]
                    ]
                    remaining += len(warnings)
                    added += sum(w not in baseline for w in warnings)
                elif (
                    warnings
                    != [
                        {k: w[k] for k in ("kind", "subject", "statement")} for w in row["warnings"]
                    ]
                    or list(result.unmentioned_files) != row["unmentioned_files"]
                ):
                    raise ValueError(f"Result changed for {row['url']}")
                print(row["url"], len(warnings), flush=True)
    if compare:
        print(f"{remaining} current warnings, including {added} new warnings")


def review(rows):
    """Resume the contributor's review, saving each decision before continuing."""
    for row in rows:
        for w in row["warnings"]:
            if w.get("human_verdict") is not None:
                continue
            print(f"\n{row['url']}/files\n{w['kind']} — {w['subject']}\n{w['statement']}")
            print(f"Codex assessment: {w['verdict']}\n{w['evidence']}")
            choice = input(
                "Your verdict [t=true positive, f=false positive, Enter=pause]: "
            ).strip()
            if not choice:
                return
            if choice not in ("t", "f"):
                raise SystemExit("No decision saved. Resume with --review.")
            w["human_verdict"] = "true_positive" if choice == "t" else "false_positive"
            w["human_note"] = input("Your evidence or correction: ").strip()
            pending = DATA.with_suffix(".tmp")
            pending.write_text(json.dumps(rows, indent=2) + "\n", encoding="utf-8")
            pending.replace(DATA)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--select", action="store_true")
    mode.add_argument("--score", action="store_true")
    mode.add_argument(
        "--compare",
        action="store_true",
        help="Measure the current checker against the frozen audit.",
    )
    mode.add_argument(
        "--review", action="store_true", help="Record your own verdicts interactively."
    )
    parser.add_argument("--human", action="store_true", help="Score the contributor's decisions.")
    args = parser.parse_args()
    if args.select:
        if DATA.exists():
            parser.error("Audit already exists")
        rows = [r for repo in REPOS for r in select(repo)]
        evaluate(rows, True)
        DATA.write_text(json.dumps(rows, indent=2) + "\n", encoding="utf-8")
    else:
        rows = json.loads(DATA.read_text(encoding="utf-8"))
        if args.review:
            review(rows)
        elif args.compare:
            evaluate(rows, False, compare=True)
            return
        elif not args.score:
            evaluate(rows, False)
    flags = [w for r in rows for w in r["warnings"]]
    field = "human_verdict" if args.human or args.review else "verdict"
    correct = sum(w.get(field) == "true_positive" for w in flags)
    false = sum(w.get(field) == "false_positive" for w in flags)
    pending = len(flags) - correct - false
    print(f"{len(rows)} PRs, {correct} true positives, {false} false positives, {pending} pending")
    print(
        f"Precision: {correct / len(flags):.3f}"
        if flags and not pending
        else "Precision pending or undefined"
    )


if __name__ == "__main__":
    main()
