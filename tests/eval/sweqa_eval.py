"""SWE-QA answer benchmark: Glowfin's answers to repository questions, scored against the
benchmark's reference answers.

`SWE-QA <https://huggingface.co/datasets/swe-qa/SWE-QA-Benchmark>`_ (Peng et al., ACL 2026
Findings; Apache-2.0) has 48 questions per Python project, each with a reference answer written
from the code at a pinned commit. For each picked question (``--per-project``, spread evenly
over the 48) two answers are made with the same LLM:

* **glowfin**: ``glowfin ask`` end to end (retrieval, answer, sentence checks) on the project
  checked out at its pinned commit;
* **direct**: the question alone, with SWE-QA's own "direct" baseline prompt: what the model
  remembers about the project.

A judge model scores both against the reference answer with SWE-QA's judging prompt
(correctness, completeness, relevance, clarity and reasoning, 1 to 20 each, 100 in all). The
paper's judge was Claude Sonnet 4.5 (ACL version), so scores from another judge compare with each
other, not with the paper's tables. Use a judge other than the answering model.

Spends tokens on an OpenAI-compatible endpoint; the key is read from ``--key-env`` in this
process. Needs full-history clones under ``--repos`` named after the projects::

    GLOWFIN_LLM_API_KEY=... python -m tests.eval.sweqa_eval --datasets DIR --repos DIR \\
        --base-url https://generativelanguage.googleapis.com/v1beta/openai/ \\
        --model gemini-3.5-flash-lite --judge-model gemini-3.1-flash-lite --out sweqa.json
    python -m tests.eval.sweqa_eval --rescore sweqa.json --judge-model ... --out sweqa2.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import shutil
import statistics
import subprocess
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, TypeVar

from glowfin.generation.citation_paths import CITATION_RE, display_citations
from tests.eval.answer_eval import _llm_factory, _UsageTap

# The commits SWE-QA's reference answers were written against (its repo_commit.txt).
PINS = {
    "astropy": "0a041d3",
    "django": "14fc2e9",
    "flask": "85c5d93",
    "matplotlib": "a5e1f60",
    "pylint": "44740e5",
    "pytest": "5989efe",
    "requests": "46e939b",
    "scikit-learn": "adb1ae7",
    "sphinx": "6c9e320",
    "sqlfluff": "db9801b",
    "sympy": "3c817ed",
    "xarray": "40119bf",
}
DIMENSIONS = ("correctness", "completeness", "relevance", "clarity", "reasoning")

# SWE-QA's baseline that answers without the code (Experiment/Script/llm_direct).
DIRECT_SYSTEM = (
    "You are a direct answer generator. Provide ONLY the direct answer to the question. Do not "
    "include explanations, citations, references, or any additional content. Give the most "
    "concise and direct response possible. \\nProvide the final answer concisely and directly, "
    "without code snippets, extra explanations or commentary."
)

# SWE-QA's judging prompt (Benchmark construction/score/llm-as-a-judge.py, Apache-2.0).
JUDGE_PROMPT = """You are a STRICT and RIGOROUS evaluator. You must rate the candidate answer STRICTLY against the reference answer. Be CONSERVATIVE with high scores - only award high scores (16-20) when the candidate answer is truly excellent and closely matches the reference answer in quality and content.

CRITICAL EVALUATION PRINCIPLES:
1. Compare the candidate answer DIRECTLY with the reference answer point by point
2. Any deviation, omission, or inaccuracy should result in score reduction
3. High scores (16-20) should be RARE - reserve them only for answers that are nearly perfect
4. Be strict about factual accuracy - even minor errors should lower the correctness score
5. Missing key points from the reference answer should significantly reduce completeness score
6. Vague or imprecise language should lower clarity scores
7. When in doubt between two score ranges, choose the LOWER one

Evaluation Criteria and Scoring Guidelines (each scored 1 to 20, total score 100):
        1. Correctness (STRICT - penalize any inaccuracies):
            20 — ONLY if completely correct with ALL core points and details accurate, matching reference answer precisely
            16-19 — Mostly correct but must have only TRIVIAL inaccuracies; any noticeable error reduces to 15 or below
            12-15 — Partially correct; has some errors or omissions that affect understanding; main points may be accurate but details are wrong
            8-11 — Several errors or ambiguities that significantly affect understanding of core information
            4-7 — Many errors; misleading or fails to convey key information correctly
            1-3 — Serious errors; completely wrong or misleading
        2. Completeness (STRICT - penalize missing information):
            20 — ONLY if covers ALL key points from reference answer without ANY omission; must match reference in depth
            16-19 — Covers most key points but missing some non-trivial information; minor omissions are acceptable
            12-15 — Missing several important key points; content is noticeably incomplete compared to reference
            8-11 — Important information largely missing; content is one-sided or superficial
            4-7 — Covers very little relevant information; seriously incomplete
            1-3 — Covers almost no relevant information; completely incomplete
        3. Relevance (STRICT - penalize off-topic content):
            20 — ONLY if content is fully focused on question topic with NO irrelevant information whatsoever
            16-19 — Mostly focused but may have minor peripheral information; any significant off-topic content reduces score
            12-15 — Generally on topic but contains some off-topic content that detracts from answer
            8-11 — Topic not sufficiently focused; contains considerable off-topic or tangential content
            4-7 — Content deviates from topic; includes excessive irrelevant information
            1-3 — Majority of content irrelevant to the question
        4. Clarity (STRICT - penalize unclear expression):
            20 — ONLY if language is exceptionally fluent, clear, and precise; very easy to understand without any ambiguity
            16-19 — Mostly fluent and clear but may have minor unclear points; any significant ambiguity reduces score
            12-15 — Generally clear but some expressions are unclear or not concise; may require effort to understand
            8-11 — Expression somewhat awkward; has ambiguity or lacks fluency that hinders understanding
            4-7 — Language obscure; sentences are not smooth; significantly hinders understanding
            1-3 — Expression confusing; very difficult to understand
        5. Reasoning (STRICT - penalize weak logic):
            20 — ONLY if reasoning is exceptionally clear, logical, and well-structured; argumentation is excellent and matches reference quality
            16-19 — Reasoning is clear and logical with solid argumentation; minor logical gaps may exist
            12-15 — Reasoning generally reasonable but has noticeable logical jumps or organization issues
            8-11 — Reasoning is average; has logical jumps or organization problems that affect understanding
            4-7 — Reasoning unclear; lacks logical order; difficult to follow
            1-3 — No clear reasoning; logic is chaotic

INPUT:
    Question:{question}
    Reference Answer:{reference}
    Candidate Answer:{candidate}

OUTPUT:
    Please output ONLY a JSON object with 5 integer fields in the range [1,20], corresponding
    to the evaluation scores:
        {{
        "correctness": <1-20>,
        "completeness": <1-20>,
        "relevance": <1-20>,
        "clarity": <1-20>,
        "reasoning": <1-20>
        }}
"""


def pick(questions: list[dict[str, str]], per_project: int) -> list[dict[str, str]]:
    """``per_project`` questions spread evenly over the list (all when 0)."""
    if not per_project or per_project >= len(questions):
        return questions
    step = len(questions) / per_project
    return [questions[int(i * step)] for i in range(per_project)]


def snapshot(clone: Path, commit: str, dest: Path) -> Path:
    """The project's files at ``commit`` (no history), as SWE-QA's clone script checks out."""
    if (dest / ".sweqa-commit").is_file() and (dest / ".sweqa-commit").read_text() == commit:
        return dest
    shutil.rmtree(dest, ignore_errors=True)
    dest.mkdir(parents=True)
    archive = subprocess.run(
        ["git", "archive", "--format=tar", commit], cwd=clone, check=True, capture_output=True
    )
    subprocess.run(["tar", "-x", "-C", str(dest)], input=archive.stdout, check=True)
    (dest / ".sweqa-commit").write_text(commit)
    return dest


def parse_scores(text: str) -> dict[str, int] | None:
    match = re.search(r"\{[^{}]*\}", text, re.S)
    if not match:
        return None
    try:
        data = json.loads(match.group(0))
        scores = {k: int(data[k]) for k in DIMENSIONS}
    except (ValueError, KeyError, TypeError):
        return None
    return scores if all(1 <= v <= 20 for v in scores.values()) else None


T = TypeVar("T")
# A score still to come (``--no-judge``); ``--rescore FILE --missing-only`` fills it in.
UNJUDGED: dict[str, Any] = {"total": None, "unjudged": True}

# A provider's outage ("high demand", 503) is waited out rather than scored: a run takes an hour,
# and one failed call would otherwise count as a wrong answer.
PATIENCE_SECONDS = (20, 60, 120, 240)
# A call the provider accepts but never answers counts as an outage too.
CALL_TIMEOUT_SECONDS = 300
_PROVIDER_ERRORS = frozenset({"llm_error", "llm_model_unavailable"})


async def patiently(call: Callable[[], Awaitable[T]]) -> T:
    """``call()``, again after a wait while the provider is overloaded or unreachable."""
    import openai

    transient = (
        openai.InternalServerError,
        openai.RateLimitError,
        openai.APIConnectionError,
        openai.APITimeoutError,
        TimeoutError,
    )
    for wait in PATIENCE_SECONDS:
        try:
            return await asyncio.wait_for(call(), CALL_TIMEOUT_SECONDS)
        except transient as exc:
            print(f"  provider busy ({type(exc).__name__}), trying again in {wait}s", flush=True)
            await asyncio.sleep(wait)
    return await asyncio.wait_for(call(), CALL_TIMEOUT_SECONDS)


async def judge(client: Any, question: str, reference: str, candidate: str) -> dict[str, Any]:
    prompt = JUDGE_PROMPT.format(question=question, reference=reference, candidate=candidate)
    for _ in range(2):
        reply = await patiently(lambda: client.complete([{"role": "user", "content": prompt}]))
        scores = parse_scores(reply)
        if scores is not None:
            return {**scores, "total": sum(scores.values())}
    return {"total": None, "raw": reply[:300]}


async def glowfin_answer(state: Any, record: Any, question: str, tap: Any) -> dict[str, Any]:
    from glowfin.api.engine import answer_events

    tap.calls.clear()
    started = time.perf_counter()
    text: list[str] = []
    events: list[tuple[str, Any]] = []
    async for event in answer_events(state, record, question):
        kind, data = event["event"], json.loads(event["data"])
        if kind == "token":
            text.append(data["text"])
        events.append((kind, data))
    answer = "".join(text).strip()
    grounding: dict[str, Any] = next((d for k, d in events if k == "grounding"), {})
    error = next((d for k, d in events if k == "error"), None)
    if error and not answer:
        answer = error.get("message", "")
    labels = [s["label"] for s in grounding.get("sentences", [])]
    return {
        "answer": display_citations(answer),
        "error": error["type"] if error else None,
        "citations": len(CITATION_RE.findall(answer)),
        "labels": labels,
        "grounding": grounding.get("score"),
        "calls": len(tap.calls),
        "tokens": sum(c["prompt"] + c["completion"] for c in tap.calls),
        "seconds": round(time.perf_counter() - started, 1),
    }


async def direct_answer(client: Any, project: str, question: str, tap: Any) -> dict[str, Any]:
    tap.calls.clear()
    started = time.perf_counter()
    user = f"Repository: {project}\n Question: {question}"
    answer = await client.complete([{"role": "user", "content": user}], system=DIRECT_SYSTEM)
    return {
        "answer": answer.strip(),
        "tokens": sum(c["prompt"] + c["completion"] for c in tap.calls),
        "seconds": round(time.perf_counter() - started, 1),
    }


def judge_client(args: argparse.Namespace) -> Any:
    return _llm_factory(
        argparse.Namespace(**{**vars(args), "model": args.judge_model or args.model})
    )()


async def run(args: argparse.Namespace) -> list[dict[str, Any]]:
    from glowfin.api.engine import build_state
    from glowfin.config import Config

    tap = _UsageTap()
    tap.install()
    work = Path(args.work_dir).expanduser()
    data_dir = work / "sweqa-index"
    shutil.rmtree(data_dir / "cache" / "answers", ignore_errors=True)  # no cached answers
    factory = _llm_factory(args)
    state = build_state(Config(data_dir=data_dir), llm_factory=factory)
    answerer, grader = factory(), judge_client(args)
    datasets, repos = Path(args.datasets).expanduser(), Path(args.repos).expanduser()
    wanted = [n for n in args.only.split(",") if n] or sorted(PINS)
    out = Path(args.out).expanduser() if args.out else None
    # Rows are saved after every question; with --resume a stopped run carries on from them.
    rows: list[dict[str, Any]] = (
        json.loads(out.read_text(encoding="utf-8")) if args.resume and out and out.is_file() else []
    )
    done = {(row["project"], row["question"]) for row in rows}
    # The baseline doesn't change when Glowfin does: reuse its answers and scores from a run.
    baseline: dict[tuple[str, str], dict[str, Any]] = {}
    if args.reuse_direct:
        saved = json.loads(Path(args.reuse_direct).expanduser().read_text(encoding="utf-8"))
        baseline = {(r["project"], r["question"]): r for r in saved}
    for project in wanted:
        questions_file = datasets / f"sweqa-{project}.jsonl"
        if not questions_file.is_file() or not (repos / project / ".git").exists():
            continue
        root = snapshot(repos / project, PINS[project], work / "sweqa-repos" / project)
        record = state.metadata.find_repo_by_source(str(root.resolve()))
        if record is None or record.status != "ready":
            record = state.metadata.get_repo(state.pipeline.index(root, name=project).repo_id)
        lines = questions_file.read_text(encoding="utf-8").splitlines()
        for item in pick([json.loads(line) for line in lines if line.strip()], args.per_project):
            question, reference = item["question"], item["answer"]
            if (project, question) in done:
                continue
            ours = await glowfin_answer(state, record, question, tap)
            for wait in PATIENCE_SECONDS:
                if ours["error"] not in _PROVIDER_ERRORS:
                    break
                print(f"  provider failed ({ours['error']}), trying again in {wait}s", flush=True)
                await asyncio.sleep(wait)
                ours = await glowfin_answer(state, record, question, tap)
            earlier = baseline.get((project, question))
            theirs = (
                earlier["direct"]
                if earlier
                else await patiently(lambda: direct_answer(answerer, project, question, tap))
            )
            row = {
                "project": project,
                "question": question,
                "glowfin": ours,
                "direct": theirs,
                "glowfin_score": UNJUDGED
                if args.no_judge
                else await judge(grader, question, reference, ours["answer"]),
                "direct_score": earlier["direct_score"]
                if earlier
                else UNJUDGED
                if args.no_judge
                else await judge(grader, question, reference, theirs["answer"]),
            }
            rows.append(row)
            if out is not None:
                out.write_text(json.dumps(rows, indent=1), encoding="utf-8")
            print(
                f"{project:9} glowfin {row['glowfin_score']['total']} direct "
                f"{row['direct_score']['total']}  {ours['error'] or 'ok'} "
                f"{ours['tokens']} tokens {ours['seconds']}s  {question[:70]}",
                flush=True,
            )
    return rows


async def rescore(args: argparse.Namespace) -> list[dict[str, Any]]:
    """Judge saved answers again (another judge model, say) without asking anything."""
    references: dict[str, str] = {}
    for path in Path(args.datasets).expanduser().glob("sweqa-*.jsonl"):
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                item = json.loads(line)
                references[item["question"]] = item["answer"]
    grader = judge_client(args)
    source = Path(args.rescore).expanduser()
    out = Path(args.out).expanduser() if args.out else None
    rows: list[dict[str, Any]] = json.loads(source.read_text())
    for row in rows:
        reference = references[row["question"]]
        for side in ("glowfin", "direct"):
            if args.missing_only and row[f"{side}_score"].get("total") is not None:
                continue
            row[f"{side}_score"] = await judge(
                grader, row["question"], reference, row[side]["answer"]
            )
        if out is not None:  # a stopped rescore carries on with --missing-only
            out.write_text(json.dumps(rows, indent=1), encoding="utf-8")
    return rows


def summary(rows: list[dict[str, Any]]) -> str:
    def mean(side: str, key: str) -> str:
        values = [r[f"{side}_score"][key] for r in rows if r[f"{side}_score"].get(key)]
        return f"{statistics.mean(values):.1f}" if values else "-"

    wins = sum((r["glowfin_score"]["total"] or 0) > (r["direct_score"]["total"] or 0) for r in rows)
    tokens = statistics.median(r["glowfin"]["tokens"] for r in rows)
    return (
        f"N={len(rows)}  glowfin {mean('glowfin', 'total')} (correctness "
        f"{mean('glowfin', 'correctness')})  direct {mean('direct', 'total')} (correctness "
        f"{mean('direct', 'correctness')})  glowfin better on {wins}  "
        f"median {tokens:.0f} tokens per Glowfin answer"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--datasets", required=True, help="folder with sweqa-<project>.jsonl")
    parser.add_argument("--repos", default="", help="folder of full-history clones")
    parser.add_argument("--work-dir", default="~/.cache/glowfin-eval/swebench")
    parser.add_argument("--only", default="", help="comma-separated project names")
    parser.add_argument("--per-project", type=int, default=12)
    parser.add_argument("--base-url", required=True, help="OpenAI-compatible endpoint")
    parser.add_argument("--model", required=True, help="model that answers")
    parser.add_argument("--judge-model", default="", help="model that scores (default: --model)")
    parser.add_argument("--key-env", default="GLOWFIN_LLM_API_KEY")
    parser.add_argument("--env-file", default=".env")
    parser.add_argument("--effort", default=None)
    parser.add_argument("--rescore", default="", help="judge the answers in this file again")
    parser.add_argument(
        "--missing-only", action="store_true", help="with --rescore: judge only unscored answers"
    )
    parser.add_argument(
        "--no-judge", action="store_true", help="answer only; judge later with --rescore"
    )
    parser.add_argument(
        "--reuse-direct", default="", help="take the direct answers and scores from this run"
    )
    parser.add_argument("--out", default="")
    parser.add_argument(
        "--resume", action="store_true", help="keep the rows in --out, ask the rest"
    )
    args = parser.parse_args(argv)
    rows = asyncio.run(rescore(args) if args.rescore else run(args))
    if not rows:
        print("No questions ran.")
        return 1
    by_project: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        by_project.setdefault(row["project"], []).append(row)
    print()
    for project, project_rows in sorted(by_project.items()):
        print(f"{project:9} {summary(project_rows)}")
    print(f"\n{'all':9} {summary(rows)}")
    if args.out:
        Path(args.out).expanduser().write_text(json.dumps(rows, indent=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
