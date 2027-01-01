# Independent evaluation of `check-pr` (128 merged PRs, 8 repos, 7 languages)

No changes were made to `src/glowfin/` during this evaluation. All PRs were selected
systematically (first 16 merged PRs per repository from GitHub's closed-PR list sorted by
most recently updated, keeping empty descriptions and zero-warning PRs). Exact PR numbers,
commit SHAs, descriptions, and timings are frozen in
`tests/eval/check_pr_independent_audit.json`.

## Repositories

| Repository | Language | Merged PRs | Warnings | True pos. | False alarms | Errors | Median ms | Max ms |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `BurntSushi/ripgrep` | Rust | 16 | 0 | 0 | 0 | 0 | 270.2 | 360.7 |
| `sharkdp/fd` | Rust | 16 | 0 | 0 | 0 | 0 | 271.3 | 664.0 |
| `spf13/cobra` | Go | 16 | 3 | 1 | 2 | 0 | 263.6 | 697.2 |
| `expressjs/express` | JavaScript | 16 | 1 | 0 | 1 | 0 | 288.0 | 593.1 |
| `colinhacks/zod` | TypeScript | 16 | 0 | 0 | 0 | 0 | 242.4 | 312.6 |
| `httpie/cli` | Python | 16 | 0 | 0 | 0 | 0 | 295.7 | 408.0 |
| `jqlang/jq` | C | 16 | 0 | 0 | 0 | 0 | 294.6 | 583.4 |
| `nlohmann/json` | C++ | 16 | 1 | 0 | 1 | 0 | 377.6 | 3435.0 |
| **Total** | **7 languages** | **128** | **5** | **1** | **4** | **0** | **290.6** | **3435.0** |

## False-alarm rate vs maintainer target

- **Maintainer target:** at most **1 wrong warning per 20 PRs** (≤ 6.4 across 128 PRs).
- **Measured:** **4 false alarms across 128 PRs = 0.63 wrong warnings per 20 PRs** (meets target).
- **Precision on emitted warnings:** **1 / 5 = 20.0%** (low only because emitted count is tiny).

## Every emitted warning (pending your manual confirmation)

### 1. `spf13/cobra#2356` (Go) — `missing`: `TestCompletionDoesNotMutateArgs` — **True positive**
- **Flagged statement:** `[x] Added \`TestCompletionDoesNotMutateArgs\` that fails without the fix and passes with it`
- **Pinned commits:** `61968e893eee2f27696c2fbc8e34fa5c4afaf7c4` → `a36b43475f0a868310fdce4ead976a0cfb8173ea`
- **Diff stat:** `completions.go` (+4/−1), `completions_test.go` (+55)
- **Diff evidence:** `completions_test.go` adds `func TestCompletionDoesNotMutateOsArgs(t *testing.T)` (with `Os` in the name), not `TestCompletionDoesNotMutateArgs`.
- **Why emitted:** `_START_CLAIM` matched `[x] Added`, Tree-sitter and `_words_in_tree()` confirmed `TestCompletionDoesNotMutateArgs` does not appear anywhere at `HEAD`. Genuine mismatch between the PR description and the diff.

### 2. `spf13/cobra#2429` (Go) — `missing`: `Makefile` — **False alarm**
- **Flagged statement:** `Updated the \`Makefile\` (\`test\` and \`richtest\` targets) to reference \`$(GO_TEST_FLAGS)\`, keeping target execution platform-independent while resolving macOS-specific link issues.`
- **Pinned commits:** `ad460ea8f249db69c943a365fb84f3a59042d54e` → `0ad02fcbcb4ce8d7bbab9bde298d7eb9cfec8634`
- **Diff stat:** `.github/workflows/test.yml` (+5), `.golangci.yml` (+15), `Makefile` (+2/−2)
- **Diff evidence:** `Makefile` is literally modified in the diff (`go test -v ./...` → `go test -v $(GO_TEST_FLAGS) ./...`).
- **Why emitted:** `mentions()` classifies extensionless filenames like `Makefile` as `kind="identifier"` rather than `path`, and `_words_in_tree()` searches only file contents, not filenames.

### 3. `spf13/cobra#2429` (Go) — `missing`: `linters.exclusions.rules` — **False alarm**
- **Flagged statement:** `Replaced the global \`allow-unused: true\` setting for \`nolintlint\` with a specific exclusion rule under \`linters.exclusions.rules\` that ignores unused \`staticcheck\` directives in \`_test.go\` files, keeping \`nolintlint\` fully active for all other linters and production files.`
- **Pinned commits:** same as #2
- **Diff evidence:** `.golangci.yml` adds `rules:` nested under `linters:` → `exclusions:`.
- **Why emitted:** `_words_in_tree()` looks for the literal dotted token `linters.exclusions.rules`; YAML/TOML/JSON nested keys sit on separate indented lines, never joined with `.`.

### 4. `expressjs/express#7668` (JavaScript) — `untouched`: `res.render()` — **False alarm**
- **Flagged statement:** `Removes the incorrect statement that \`res.render()\` always responds with a status code of 200 when no callback is provided.`
- **Pinned commits:** `4c2121fd08bec33edc77ed7035292a514f82b080` → `06791c3910565ade1cde2351d7727b5a11ac054e`
- **Diff stat:** 14 files changed (+217/−71), including `lib/response.js` (+42/−10)
- **Diff evidence:** `lib/response.js` lines 899–910 remove that exact sentence from the JSDoc block immediately above `res.render = function render(view, options, callback)`.
- **Why emitted:** Tree-sitter's function node span does not include the preceding JSDoc comment (especially with Express's blank line between JSDoc and assignment), and the edited comment lines do not contain the literal string `res.render`.

### 5. `nlohmann/json#6354` (C++) — `no_tests`: `tests` — **False alarm**
- **Flagged statement:** `While writing tests from the documentation, I found pages that miss exceptions, show examples that do not compile, or describe requirements the library does not have.`
- **Pinned commits:** `8dce12d39a9e4b22425bb1d93ad19a9798c33a8e` → `f39ab6526b69cb14fceb38c6cbc269eb18bdee6b`
- **Diff stat:** 17 Markdown documentation files (`docs/mkdocs/docs/...`, +64/−31)
- **Diff evidence:** No test files changed; the PR is a docs-only correction PR.
- **Why emitted:** `_CLAIM` matched the gerund phrase `writing tests` inside an introductory subordinate clause (`"While writing tests..., I found..."`), which describes background discovery rather than claiming this PR added tests.

## Separate planted-mismatch evaluation (56 fresh PRs, 7 per repo)

Frozen in `tests/eval/check_pr_independent_planted.json`.

- **Positive recall:** **169 / 171 = 98.8%**
  - `missing`: **56 / 56 = 100.0%**
  - `untouched`: **54 / 55 = 98.2%**
  - `no_tests`: **27 / 28 = 96.4%**
  - `no_docs`: **32 / 32 = 100.0%**
- **Negative/contextual controls triggered:** **0 / 56 = 0.0%**

Both missed positive cases reveal real things worth noting:
1. `expressjs/express#6689` (`untouched`, `Updates \`format\`.`): **Genuine general bug** — Python's `builtins.format` suppressed a real JavaScript function named `format`.
2. `nlohmann/json#6354` (`no_tests`, `Added two unit tests.`): **Evaluation artifact of false alarm #5** — the baseline already had `("no_tests", "tests")` from `"While writing tests..."`, so the delta check (`warnings - baseline`) subtracted it out.

## Runtime profile (`_words_in_tree` overhead)

- **All 128 PRs:** min `194.7 ms`, median `290.6 ms`, mean `338.0 ms`, p95 `510.1 ms`, max `3435.0 ms`
- **PRs triggering `_words_in_tree()` (4 / 128 = 3.1%):**
  - total median `586.3 ms`, max `697.2 ms`
  - **scan-only** median `57.3 ms`, mean `58.4 ms`, max `77.3 ms`
- **PRs without `_words_in_tree()` (124 / 128 = 96.9%):** median `289.6 ms`, mean `329.9 ms`, max `3435.0 ms`

`_words_in_tree()` introduced **~58 ms average overhead** when triggered (and was not triggered on 96.9% of PRs). The single `3435.0 ms` outlier (`nlohmann/json#6354`) had `word_scan=0.0 ms` and was dominated by parsing/diffing 17 large documentation files.

## Failure patterns (general vs repo-specific)

### General implementation problems
1. **Python builtins/stdlib filter applied to all languages** (`expressjs/express#6689` planted miss): skipping `builtins` and `sys.stdlib_module_names` unconditionally suppresses real symbols like `format`, `map`, `filter`, `match`, `compile`, `open`, `range`, `type` in JS/TS/Go/Rust/C/C++ repositories.
2. **Gerund subordinate clauses match `_CLAIM`** (`nlohmann/json#6354`): `"While writing tests..., I found..."` triggers `no_tests` despite not claiming the PR added tests.
3. **Extensionless filenames treated as code identifiers** (`spf13/cobra#2429` `Makefile`): filenames without extensions (`Makefile`, `Dockerfile`, `Rakefile`, `Justfile`, etc.) aren't matched against `changed_paths` / `history.tree()`.
4. **Dotted config paths don't match nested YAML/TOML/JSON keys** (`spf13/cobra#2429` `linters.exclusions.rules`): `_words_in_tree()` requires a literal dotted string on one line.
5. **Leading JSDoc / doc-comment edits outside function body spans** (`expressjs/express#7668` `res.render()`): editing a doc comment separated from a function assignment by a blank line isn't linked back to that function.

### Repository-specific edge cases
- `expressjs/express` separates JSDoc blocks from `res.foo = function` assignments with a blank line (per its `.eslintrc.yml` `maxLines: 2`), which makes comment-to-function attribution harder.
- `nlohmann/json` has large Markdown API pages (17 touched in `#6354`), explaining the 3.4s runtime outlier.

## Reproduce

```sh
uv run python -m tests.eval.check_pr_independent --select
uv run python -m tests.eval.check_pr_independent --planted
```
