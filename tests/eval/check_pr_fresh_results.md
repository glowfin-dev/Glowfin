# Fresh PR description checker evaluation for #24

This independent evaluation sampled **54 merged pull requests** from three repositories outside the original `pallets` development corpus (18 each from `psf/requests`, `pytest-dev/pytest`, and `pydantic/pydantic`).

| Repository | Merged PRs | Initial warnings | Final warnings | True positives | False positives |
| --- | ---: | ---: | ---: | ---: | ---: |
| psf/requests | 18 | 14 | 0 | 0 | 0 |
| pytest-dev/pytest | 18 | 21 | 3 | 0 | 3 |
| pydantic/pydantic | 18 | 23 | 1 | 0 | 1 |
| **Total** | **54** | **58** | **4** | **0** | **4** |

For each repository, `tests/eval/check_pr_fresh.py` collected the first 18 merged PRs from GitHub's closed-PR list sorted by most recently updated, keeping empty descriptions and zero-warning PRs. Replaying the saved commit SHAs checks the exact descriptions captured at collection time.

## Findings

### Initial fresh run (58 warnings)

Every emitted warning was inspected against the saved description and diff and classified as a false positive (**0/58 = 0%**):

- **5 warnings** were Dependabot HTML changelog quotes (`<blockquote>` / `<details>`) in `psf/requests` #7010 and #7026 triggering `no_docs`.
- **53 warnings** were backticked names in non-change sentences: stdlib/third-party modules (`ssl`, `math`, `pickle`, `typing`, `typing_extensions`, `difflib.ndiff`, `json.loads`, `annotated_types`), dev tools (`ruff`, `mypy`, `grep`), branch names (`main`), commit SHAs (`b252dc21`), directory/category names (`changelog`, `reproducer`, `improvement`, `bugfix`), and background/backport explanations.

### Final run after tightening filters (4 warnings)

Removing the ambiguous words `call`, `patch`, and `set` from `_CHANGE_VERB` and skipping hex commit SHAs (7–40 characters containing both digits and letters) reduced the 10 warnings to **4** across the 54 fresh merged PRs (and kept **0 warnings** across the 51 `pallets` merged PRs):

- **4 wrong warnings across 105 merged PRs = 0.76 per 20 PRs** (meets the maintainer's threshold of ≤ 1 wrong warning per 20 PRs).
- `pytest-dev/pytest` #15048 (`untouched`, `pytest.exit()`): explains preserved exit statuses; `pytest.exit()` is not edited.
- `pytest-dev/pytest` #15317 (`missing`, `improvement` and `bugfix`): towncrier changelog filename categories, not code symbols.
- `pydantic/pydantic` #14692 (`untouched`, `GenerateJsonSchema.bool_schema`): states a JSON example in `docs/internals/architecture.md` matches that method.

### Recall (what it catches)

See `tests/eval/check_pr_planted_results.md` (reproduced with `uv run python -m tests.eval.check_pr_planted`).

To reproduce the false-alarm check:

```sh
uv run python -m tests.eval.check_pr_realworld --compare
uv run python -m tests.eval.check_pr_fresh --compare
uv run python -m tests.eval.check_pr_fresh --score
```
