# Post-fix independent evaluation results for #24

Replayed against the exact frozen datasets (`check_pr_independent_audit.json`,
`check_pr_audit.json`, `check_pr_fresh_audit.json`) after implementing the four targeted
correctness fixes. The original pre-fix evaluation files (`check_pr_independent_audit.json`,
`check_pr_independent_planted.json`, and `check_pr_independent_results.md`) are preserved
unchanged.

The two post-fix JSON outputs are intentionally not committed because they are
deterministically reproducible from `check_pr_independent_audit.json` and
`check_pr_independent.py` (see **Reproduce** below).

## Pre-fix vs post-fix summary

| Evaluation | Pre-fix | Post-fix |
| --- | ---: | ---: |
| `pallets` (51 merged PRs) | 0 warnings | 0 warnings |
| Requests / Pytest / Pydantic (54 merged PRs) | 0 warnings | 0 warnings |
| Independent 128 merged PRs (8 repos, 7 languages) | 5 warnings (1 TP, 4 FP = 0.63 FP/20 PRs) | **1 warning (1 TP, 0 FP = 0.00 FP/20 PRs)** |
| Planted positive recall (56 fresh PRs) | 169 / 171 (98.8%) | **171 / 171 (100.0%)** |
| Negative / contextual controls triggered (56 PRs) | 0 / 56 | **0 / 56** |

## Post-fix warnings on the 128 independent PRs

1. **`spf13/cobra#2356` (Go)** — `missing`: `TestCompletionDoesNotMutateArgs` — **True positive**
   (diff adds `TestCompletionDoesNotMutateOsArgs`).

(The other two earlier false alarms — `spf13/cobra#2429` `linters.exclusions.rules` and `expressjs/express#7668` `res.render()` — no longer trigger under the bounded `_OBJECT_PREFIX` rule.)

Resolved by the targeted fixes:
- `spf13/cobra#2429` (`Makefile`) — matched via unambiguous Git path basename.
- `nlohmann/json#6354` (`no_tests` from `"While writing tests..."`) — rejected as a subordinate gerund clause.
- `expressjs/express#6689` (planted `Updates \`format\`.`) — no longer suppressed by Python `builtins.format` (genuine checker fix).
- `nlohmann/json#6354` (planted `"Added two unit tests."`) — previously masked by `(kind, subject)` baseline subtraction from the `"While writing tests..."` false alarm (evaluation/false-alarm fix, not a new detection capability).

## Planted recall breakdown (56 fresh PRs)

- `missing`: **56 / 56 (100.0%)**
- `untouched`: **55 / 55 (100.0%)**
- `no_tests`: **28 / 28 (100.0%)**
- `no_docs`: **32 / 32 (100.0%)**
- Negative / contextual controls triggered: **0 / 56**

## Reproduce

```sh
uv run python -m tests.eval.check_pr_independent --replay --out /tmp/check_pr_independent_postfix.json
uv run python -m tests.eval.check_pr_independent --planted --out /tmp/check_pr_independent_postfix_planted.json
```

On Windows PowerShell, pass `--out $env:TEMP\check_pr_independent_postfix.json` and
`--out $env:TEMP\check_pr_independent_postfix_planted.json`.
