"""Answer benchmark: ask real questions end to end with the configured LLM and measure the cost.

Unlike ``run_eval`` (retrieval only, no tokens), this spends real LLM tokens, so it runs a small,
fixed subset of the retrieval benchmark's questions (every ``--every``-th case of each suite,
default every 6th: 18 questions) and reports per answer:

* tokens in (and how many the provider served from its cache), tokens out, LLM calls;
* time to the first progress event, to the first answer text, and in total;
* sentences shown and dropped, lines per citation, grounding score and per-sentence labels;
* whether the answer cites the code the question is about (the retrieval benchmark's targets).

Token counts are captured at the OpenAI SDK call, so the same script also measures older
versions of Glowfin whose clients don't report usage. Needs the backend's API key (GROQ_API_KEY
for the default backend).

Usage::

    python -m tests.eval.answer_eval --out answers.json
    python -m tests.eval.answer_eval --compare before.json after.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import statistics
import sys
import time
from pathlib import Path
from typing import Any

from glowfin.generation.citation_paths import CITATION_RE, decode_path, display_citations
from tests.eval.run_eval import CASES_DIR, Case, _hits, load_suite


class _UsageTap:
    """Wraps ``chat.completions.create`` to ask for and record token usage of every call."""

    def __init__(self) -> None:
        self.calls: list[dict[str, int]] = []

    def install(self) -> None:
        from openai.resources.chat.completions import AsyncCompletions

        original = AsyncCompletions.create
        tap = self

        async def create(self: Any, *args: Any, **kwargs: Any) -> Any:
            if kwargs.get("stream"):
                kwargs.setdefault("stream_options", {"include_usage": True})
            response = await original(self, *args, **kwargs)
            if not kwargs.get("stream"):
                tap._record(getattr(response, "usage", None))
                return response
            return _TappedStream(response, tap)

        AsyncCompletions.create = create  # type: ignore[method-assign]

    def _record(self, usage: Any) -> None:
        if usage is None:
            return
        details = getattr(usage, "prompt_tokens_details", None)
        cached = getattr(details, "cached_tokens", 0) if details is not None else 0
        if isinstance(details, dict):
            cached = details.get("cached_tokens", 0)
        self.calls.append(
            {
                "prompt": int(usage.prompt_tokens or 0),
                "cached": int(cached or 0),
                "completion": int(usage.completion_tokens or 0),
            }
        )


class _TappedStream:
    def __init__(self, stream: Any, tap: _UsageTap) -> None:
        self.stream, self.tap = stream, tap

    def __aiter__(self) -> Any:
        async def gen() -> Any:
            usage = None
            async for chunk in self.stream:
                usage = getattr(chunk, "usage", None) or usage
                extra = getattr(chunk, "model_extra", None) or {}
                groq = extra.get("x_groq") if isinstance(extra, dict) else None
                if usage is None and isinstance(groq, dict) and groq.get("usage"):
                    from types import SimpleNamespace

                    usage = SimpleNamespace(**groq["usage"])
                yield chunk
            self.tap._record(usage)

        return gen()


def _llm_factory(args: argparse.Namespace) -> Any:
    """An OpenAI-compatible client for the endpoint given on the command line.

    The key is read from the environment variable named by ``--key-env`` (or from ``.env``)
    inside this process, so it never appears on a command line.
    """
    import inspect

    from dotenv import dotenv_values

    from glowfin.generation.llm.openai import OpenAIClient

    key = os.environ.get(args.key_env) or dotenv_values(args.env_file).get(args.key_env) or ""
    if not key:
        raise SystemExit(f"{args.key_env} is not set (environment or .env)")
    extra: dict[str, Any] = {}
    if "legacy_params" in inspect.signature(OpenAIClient).parameters:
        extra["legacy_params"] = True  # max_tokens, as every compatible server accepts

    def factory() -> Any:
        # Free tiers allow few requests per minute; wait them out rather than fail the run.
        client = OpenAIClient(
            api_key=key, model=args.model, base_url=args.base_url, max_retries=10, **extra
        )
        client.effort = args.effort
        return client

    return factory


def pick_cases(
    every: int, work_dir: Path, suites: list[str] | None = None
) -> list[tuple[str, Path, Case]]:
    picked: list[tuple[str, Path, Case]] = []
    for path in sorted(CASES_DIR.glob("*.json")):
        if suites and path.stem not in suites:
            continue
        name, root, cases = load_suite(path, work_dir)
        picked += [(name, root, case) for case in cases[::every]]
    return picked


async def run(args: argparse.Namespace) -> dict[str, Any]:
    from glowfin.api.engine import answer_events, build_state
    from glowfin.config import Config

    tap = _UsageTap()
    tap.install()
    data_dir = args.work_dir.expanduser() / "data"
    config = Config(data_dir=data_dir)  # type: ignore[call-arg]
    # Fresh answers every run: a cached answer would cost no tokens and skew the numbers.
    shutil.rmtree(data_dir / "cache" / "answers", ignore_errors=True)
    state = build_state(config, llm_factory=_llm_factory(args) if args.base_url else None)
    cases = pick_cases(args.every, args.work_dir.expanduser(), args.suite)
    results = []
    for name, root, case in cases:
        record = next(
            (r for r in state.metadata.list_repos() if r.source == str(root.resolve())), None
        )
        if record is None:
            record = state.metadata.get_repo(state.pipeline.index(root, name=name).repo_id)
        tap.calls.clear()
        started = time.perf_counter()
        first_status = first_token = None
        text, events = [], []
        async for event in answer_events(state, record, case.query):
            kind, data = event["event"], json.loads(event["data"])
            now = time.perf_counter() - started
            if kind == "status" and first_status is None:
                first_status = now
            if kind == "token":
                first_token = first_token if first_token is not None else now
                text.append(data["text"])
            events.append((kind, data))
        total = time.perf_counter() - started
        answer = "".join(text).strip()
        spans = [(decode_path(f), int(a), int(b or a)) for f, a, b in CITATION_RE.findall(answer)]
        grounding = next((d for k, d in events if k == "grounding"), {})
        error = next((d for k, d in events if k == "error"), None)
        done = next((d for k, d in events if k == "done"), {})
        results.append(
            {
                "suite": name,
                "query": case.query,
                "answer": display_citations(answer),
                "error": error["type"] if error else None,
                "calls": len(tap.calls),
                "prompt_tokens": sum(c["prompt"] for c in tap.calls),
                "cached_tokens": sum(c["cached"] for c in tap.calls),
                "completion_tokens": sum(c["completion"] for c in tap.calls),
                "first_status": first_status,
                "first_token": first_token,
                "seconds": round(total, 2),
                "citation_lines": [b - a + 1 for _, a, b in spans],
                "cites_target": any(_hits(f, a, b, case.targets) for f, a, b in spans),
                "grounding": grounding.get("score"),
                "labels": [s["label"] for s in grounding.get("sentences", [])],
                "dropped": done.get("dropped_sentences"),
            }
        )
        r = results[-1]
        print(
            f"  {r['error'] or 'ok':>18}  {r['prompt_tokens']:>6}+{r['completion_tokens']:<5} "
            f"{r['seconds']:>5.1f}s  {case.query[:60]}"
        )
    return {
        "label": args.label,
        "model": args.model or state.config.generation.llm_model,
        "effort": args.effort,
        "answers": results,
        "summary": summarise(results),
    }


def summarise(results: list[dict[str, Any]]) -> dict[str, Any]:
    answered = [r for r in results if not r["error"]]
    lines = [n for r in answered for n in r["citation_lines"]]

    def median(values: list[float]) -> float | None:
        return round(statistics.median(values), 2) if values else None

    billed = [r["prompt_tokens"] + r["completion_tokens"] - r["cached_tokens"] for r in results]
    labels = [label for r in answered for label in r["labels"]]
    return {
        "questions": len(results),
        "answered": len(answered),
        "not_found": sum(r["error"] == "not_found" for r in results),
        "failed": sum(bool(r["error"]) and r["error"] != "not_found" for r in results),
        "cites_target": round(sum(r["cites_target"] for r in answered) / max(len(answered), 1), 3),
        "tokens_mean": round(
            statistics.mean(r["prompt_tokens"] + r["completion_tokens"] for r in results)
        )
        if results
        else 0,
        "billed_tokens_mean": round(statistics.mean(billed)) if billed else 0,
        "completion_tokens_mean": round(statistics.mean(r["completion_tokens"] for r in results))
        if results
        else 0,
        "multi_call_share": round(sum(r["calls"] > 1 for r in results) / max(len(results), 1), 3),
        "seconds_p50": median([r["seconds"] for r in results]),
        "first_token_p50": median([r["first_token"] for r in results if r["first_token"]]),
        "first_status_p50": median([r["first_status"] for r in results if r["first_status"]]),
        "citation_lines_median": median([float(n) for n in lines]),
        "grounding_mean": round(
            statistics.mean(r["grounding"] for r in answered if r["grounding"] is not None), 3
        )
        if any(r["grounding"] is not None for r in answered)
        else None,
        "verified_share": round(labels.count("verified") / len(labels), 3) if labels else None,
    }


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--every", type=int, default=6, help="take every n-th case per suite")
    parser.add_argument("--suite", action="append", help="suite name (default: all)")
    parser.add_argument("--work-dir", type=Path, default=Path("~/.cache/glowfin-eval"))
    parser.add_argument("--out", type=Path)
    parser.add_argument("--label", default="")
    parser.add_argument("--compare", nargs=2, type=Path, metavar=("BEFORE", "AFTER"))
    parser.add_argument("--base-url", help="OpenAI-compatible endpoint (default: configured LLM)")
    parser.add_argument("--model", help="model id at --base-url")
    parser.add_argument("--key-env", default="GLOWFIN_LLM_API_KEY", help="variable holding the key")
    parser.add_argument("--effort", help="reasoning effort (low, medium, high)")
    parser.add_argument("--env-file", default=".env", help="where to look for --key-env too")
    args = parser.parse_args(argv)
    if args.compare:
        before, after = (json.loads(p.read_text())["summary"] for p in args.compare)
        for key in after:
            print(f"{key:>24}: {before.get(key)} -> {after[key]}")
        return 0
    report = asyncio.run(run(args))
    for key, value in report["summary"].items():
        print(f"{key:>24}: {value}")
    if args.out:
        args.out.write_text(json.dumps(report, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
