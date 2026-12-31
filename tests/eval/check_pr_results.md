# PR description checker evaluation for #24

The checker produced 39 warnings on 51 merged PRs. Inspected each warning against its description and diff and classified all 39 as false positives. **Observed warning precision was 0/39 = 0%.** The target is 90%. Human review is pending.

| Repository | Merged PRs | Warnings | True positives | False positives |
| --- | ---: | ---: | ---: | ---: |
| pallets/click | 17 | 7 | 0 | 7 |
| pallets/flask | 17 | 18 | 0 | 18 |
| pallets/jinja | 17 | 14 | 0 | 14 |

For each repository the collector took the first 17 merged PRs in GitHub's closed-PR list sorted by most recently updated. It kept PRs with empty descriptions and zero warnings. The three Python projects share a maintainer organisation and contributor templates, which limits generalisation. The corpus records the body at collection time, the merge timestamp and both commit IDs. Replaying the corpus checks the saved body against those commits even if GitHub's description or ordering later changes.

A true positive identifies a genuine discrepancy between a claim of work and the committed diff. Instructions, background, examples and descriptions of external tools do not claim a repository change. Each emitted warning counts once, including repeated warnings from the same template on different PRs. Unmentioned files are informational and excluded from precision. This audit does not measure recall.

## Review the findings

### Follow-up after four contributor verdicts

All four confirmed false positives (Click #3936, #1795 twice, and #3919) disappeared after checking changed TOML lines and excluding branch-target mentions, verification checklist commands and hidden template instructions. Replaying the same 51 cases produced 21 warnings, all present in the original 39. On the original Codex labels this gives 0/21 precision. This is a development sample; evaluate a fresh sample after tuning. Use `uv run python -m tests.eval.check_pr_realworld --compare` to reproduce the warning counts. The audit and its human-review fields refer to the original run.

Start with Click #3936. The PR says it allows version 4 of `flit_core`. Its pyproject changes the build requirement from `<4` to `<5`, exactly as described. The missing-name warning is a false positive. In Flask #5865 the instruction to add tests appears inside an HTML template comment. In Jinja #2098, `__version__` is touched by a change from a direct assignment to dynamic attribute access. Each warning's exact sentence, assessment and evidence are in `check_pr_audit.json`.

From the repository root:

```sh
uv run python -m tests.eval.check_pr_realworld            # replay frozen inputs, requires network
uv run python -m tests.eval.check_pr_realworld --score    # score the recorded Codex assessments
uv run python -m tests.eval.check_pr_realworld --review   # inspect and record your own decisions
uv run python -m tests.eval.check_pr_realworld --score --human
```

Review mode shows the PR files link, warning, quoted claim and proposed rationale. Compare the saved description to the changed files, enter your verdict and note the evidence. Press Enter at the verdict prompt to pause. The next run resumes with the first undecided warning. The human precision is reported once every warning has a decision.
