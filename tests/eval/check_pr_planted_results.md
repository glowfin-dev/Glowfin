# Planted-mismatch recall evaluation for #24

Evaluated **54 merged PRs** (9 from each of 6 repositories) with
deliberately wrong claims planted one at a time into the real PR description.

**Overall recall: 153/153 = 100.0%**

## By mismatch kind

| Kind | Planted | Caught | Recall |
| --- | ---: | ---: | ---: |
| `missing` | 54 | 54 | 100.0% |
| `untouched` | 54 | 54 | 100.0% |
| `no_tests` | 22 | 22 | 100.0% |
| `no_docs` | 23 | 23 | 100.0% |

## By repository

| Repository | Planted | Caught | Recall |
| --- | ---: | ---: | ---: |
| pallets/click | 20 | 20 | 100.0% |
| pallets/flask | 26 | 26 | 100.0% |
| pallets/jinja | 27 | 27 | 100.0% |
| psf/requests | 35 | 35 | 100.0% |
| pydantic/pydantic | 27 | 27 | 100.0% |
| pytest-dev/pytest | 18 | 18 | 100.0% |

## Missed planted claims

None — every planted mismatch was caught.

## Reproduce

```sh
uv run python -m tests.eval.check_pr_planted
uv run python -m tests.eval.check_pr_planted --write-report
```
