# PR description checker evaluation for #24

Consolidated evaluation for `glowfin check-pr`. Only three evaluation files are kept in
`tests/eval/`:

- `check_pr_eval.py` — replay and planted-mismatch evaluation script (also provides the shared
  statement-attributable scorer used by `tests/unit/test_check_pr.py`).
- `check_pr_cases.json` — compact list of **233 merged PR links and pinned `base`/`head` SHAs**
  across 14 repositories and 7 languages (Rust, Go, JavaScript, TypeScript, Python, C, C++),
  without stored descriptions.
- `check_pr_results.md` — this summary page.

> **Live-description caveat:** `check_pr_cases.json` pins exact `base` and `head` commits, but
> `check_pr_eval.py` fetches PR descriptions live from GitHub unless `--descriptions-from` is
> supplied with saved backups. Live PR descriptions may be edited after merge, so future replay
> counts can differ slightly from the snapshot results below.

## Current results (233 pinned merged PRs, 14 repos, 7 languages)

| Measure | Result |
| --- | --- |
| Merged-PR replay (233 PRs) | **1 warning total: 1 true positive, 0 false alarms** |
| True positive | `spf13/cobra#2356` (`missing`: `TestCompletionDoesNotMutateArgs`; diff adds `TestCompletionDoesNotMutateOsArgs`) |
| Planted positive recall (56 PRs, 4 per repo) | **166 / 166 = 100.0%** (`missing` 56/56, `untouched` 56/56, `no_tests` 27/27, `no_docs` 27/27) |
| Negative / contextual controls (56 PRs) | **0 / 56 triggered** |

Repositories in `check_pr_cases.json`: `BurntSushi/ripgrep` (16), `sharkdp/fd` (16),
`spf13/cobra` (16), `expressjs/express` (16), `colinhacks/zod` (16), `httpie/cli` (16),
`jqlang/jq` (16), `nlohmann/json` (16), `pallets/click` (17), `pallets/flask` (17),
`pallets/jinja` (17), `psf/requests` (18), `pytest-dev/pytest` (18), and `pydantic/pydantic` (18).

## Earlier rounds (brief history)

- Initial 51-PR `pallets` development audit: 39 warnings (all false alarms) → 21 → 0 after
  checking changed TOML lines, doc-claim lines, hidden HTML comments, and non-claim context.
- 54-PR Requests/Pytest/Pydantic corpus: 58 warnings → 10 → 4 → 0 after stripping quoted HTML
  blocks and requiring a leading change verb.
- Independent 128-PR multi-language corpus (8 unused repos): pre-fix 5 warnings (1 TP, 4 FP;
  `_words_in_tree()` ran on 4/128 PRs, mean 58.4 ms) and 169/171 planted recall → 1 warning
  (1 TP, 0 FP) and 171/171 planted recall after targeted fixes.
- Maintainer's review run (614 merged PRs, 12 projects, pre-final-round): 4 warnings (1 TP,
  3 FP); narrowing `missing`/`untouched` removed 2 of those 3 false alarms.
- Final pass added shallow-clone skipping and `HEAD^1` base selection in `action.yml`, general
  clause-aware verb-to-name matching, safe HTML/code/quote/unticked-item stripping, Q&A negative
  and test-dependency filtering, scoped PR test/doc path matching (`tests.py`, `*Tests.cs`,
  `.feature`, plain `README`, `docs/`), and the narrower `missing`/`untouched` rules above.

## Trade-offs of the narrower rules

- `untouched` only flags functions, methods, constructors, classes, and files (not constants,
  plain text tokens, or config keys).
- `missing` is suppressed if the last dotted segment appears anywhere at `HEAD` or was removed
  by the PR, even without a removal verb.

## Reproduce

```sh
uv run python -m tests.eval.check_pr_eval --replay
uv run python -m tests.eval.check_pr_eval --planted
```
