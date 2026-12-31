---
title: Check docs on every pull request
description: Set up the Glowfin GitHub Action so every pull request is checked for the documentation it makes stale, and every release for the drift it brings.
sidebar:
  order: 2
---

In this tutorial you add Glowfin's documentation drift check to a GitHub repository. When you
finish, a pull request that renames a function, removes a flag, moves a file or changes a default
that the docs mention gets an annotation on the stale line, a comment with the report and a
failing check. Each release gets the list of drift it brings.

The check needs no LLM, no API key and no index: it reads the docs, the code and the git history.
Checking prose statements with an LLM as well is an optional step near the end.

## Before you start

You need:

- a GitHub repository with documentation (a README, a docs folder, or both) and permission to
  add workflows to it;
- Glowfin installed on your machine, to look at the drift that is already there (see
  [Installation](/docs/getting-started/installation/));
- a full clone of the repository, not a shallow one: the history is how Glowfin recognises
  renamed and removed names.

## Step 1: see the drift that is already there

In the repository's folder, run:

```sh
glowfin drift . --no-llm
```

`--no-llm` runs only the checks that need nothing but the files and their history: names, values
and links. It takes seconds and costs nothing. The report groups problems by confidence:

- **Stale or contradicted**: hard evidence, such as the commit that removed a name. These will
  fail the check in CI.
- **Probably stale (please check)**: strong evidence, but a person should look. These are
  listed, and don't fail the check unless you ask them to.

Each problem shows the documentation line, the statement, why it is wrong, the fix when one is
certain, and an ID at the end. If the report says "No stale or contradicted documentation
found.", go to [step 3](#step-3-add-the-workflow).

[Drift detection](/docs/concepts/drift/#confidence) explains what decides each level.

## Step 2: clear the existing drift

On a pull request, the check only reports the drift that pull request causes, so drift that is
already there won't block anyone. Runs on your default branch check everything, though, so clear
it first.

Let Glowfin apply the fixes it is certain about, then review them:

```sh
glowfin drift . --no-llm --fix
git diff
```

`--fix` rewrites a name the code renamed, a link to a file that moved and a default the code
changed, and only when there is exactly one right fix. Commit the edits you agree with.

For each finding that is left, pick one of these:

- **Fix the docs by hand**, using the report's reason and the code it points at.
- **Dismiss it** when the docs are right to differ from the code, for example a migration note
  that quotes an old flag on purpose. Add its ID to `.glowfin.toml` at the repository root, with
  the reason, where reviewers can see it:

  ```toml
  [drift.dismissed]
  "9718b996513b22d3" = "The old flag is quoted on purpose: it is the migration example."
  ```

- **Record a baseline** when you want to adopt the check now and deal with the old drift later.
  A baseline is a JSON report whose findings are treated as known:

  ```sh
  glowfin drift . --no-llm --format json --out .github/drift-baseline.json
  ```

  Commit the file. Findings are matched by ID, which doesn't change when lines move, so the old
  findings stay hidden while new drift is still reported.

Check that a run on the default branch will pass. Leave out `--baseline` if you didn't make one:

```sh
glowfin drift . --no-llm --ci --baseline .github/drift-baseline.json
```

`--ci` exits with code 1, and says how many findings, when something would fail the check. It
exits with 0 when nothing would.

## Step 3: add the workflow

Create `.github/workflows/docs-drift.yml`:

```yaml
name: Documentation drift

on:
  pull_request:
  push:
    branches: [main]

permissions:
  contents: read
  pull-requests: write # for the comment

jobs:
  drift:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
        with:
          fetch-depth: 0 # the history is how renamed and removed names are recognised
      - uses: glowfin-dev/Glowfin@main
        with:
          comment: "true"
          baseline: .github/drift-baseline.json # only if you made one in step 2
```

If your default branch isn't `main`, change `branches` to its name. `@main` runs the latest
version of the action; to pin one, use a commit SHA instead.

Here is what the workflow does:

- `fetch-depth: 0` fetches the whole history. With a shallow clone, the action warns that only
  the fetched history can be searched.
- The action installs Glowfin, runs the checks that need no LLM, annotates each problem on its
  documentation line, writes the report to the job summary, and fails the job on `high`
  confidence problems.
- On a pull request, the action compares with the branch it merges into and reports only
  the drift the pull request caused: in documentation it edited, pointing at code it edited, or
  naming something it removed. On a push, it checks everything.
- `comment: "true"` keeps one comment with the report on the pull request, which is why the
  workflow asks for `pull-requests: write`.

Commit the workflow to your default branch. The first run, on that push, checks all of the
documentation and should pass after step 2.

Glowfin's own repository runs the same action on every push and pull request: see the
`docs-drift` job in
[ci.yml](https://github.com/glowfin-dev/Glowfin/blob/main/.github/workflows/ci.yml).

## Step 4: open a pull request that leaves the docs behind

To see the check at work, make a change that the docs don't follow. Pick a function your README
mentions in backticks, rename it in the code (and its callers), and leave the README as it is.
Push the change on a branch and open a pull request.

When the **Documentation drift** check finishes, it has failed, and you can read why in four
places:

- **The annotations.** The check run's page lists one annotation per problem, on the README line
  that names the old function. When that line is part of the pull request's diff, GitHub also
  shows it in **Files changed**.
- **The job summary.** It holds the full Markdown report.
- **The pull request comment.** It holds the same report. The finding gives the README line, the
  statement, why it is stale (the function is no longer in the code, with the commit that removed
  it), the fix (the new name, taken from that commit), the lines where the function was before
  the change, and the finding's ID.
- **The failing step.** It says how many stale or contradicted statements were found at `high`
  confidence or above, and points to the job summary.

## Step 5: fix or dismiss the finding

To fix it, update the README to the new name and push. The check runs again and passes, and the
comment is updated to say that no stale or contradicted documentation was found.

You can have Glowfin post its certain fixes for you. With `suggestions: "true"`, each certain fix
on a line the pull request touches is posted as a suggested change, which the author applies
with one click. A suggestion is posted once, not again on every push:

```yaml
      - uses: glowfin-dev/Glowfin@main
        with:
          comment: "true"
          suggestions: "true"
```

If the docs are right to differ from the code, a maintainer can dismiss the finding with a
comment on the pull request, giving its ID and the reason:

```text
/glowfin dismiss 9718b996513b22d3 The old flag is quoted on purpose: it is the migration example.
```

The dismissal takes effect on the next run (push again, or re-run the job). Only comments by the
repository's owners, members and collaborators count, so nobody else can silence a finding.
`/glowfin restore 9718b996513b22d3` takes it back. A dismissal made in a comment lasts as long as
that pull request; to keep it, copy the ID and reason into `[drift.dismissed]` in
`.glowfin.toml`, as in step 2.

[Suppress findings](/docs/guides/drift-reports/#suppress-findings) lists every other way to keep a
finding out of reports.

## Step 6 (optional): check prose statements with an LLM

The checks so far cover names, values and links. To also check other concrete statements
("returns an empty list when nothing matches", "retries three times"), give the action an LLM.
Add your provider's API key as a repository secret (here `GROQ_API_KEY`), then:

```yaml
      - uses: glowfin-dev/Glowfin@main
        with:
          comment: "true"
          llm: "true"
          llm-backend: groq
          llm-api-key: ${{ secrets.GROQ_API_KEY }}
```

With `llm: "true"`, the action downloads the local models, indexes the repository and caches the
index, the models and the verdicts between runs, so a pull request only pays for the statements
its changes touch. Findings from the LLM are `medium` confidence: they appear in the annotations
and the comment, but don't fail the check unless you also set `fail-on: medium`.
[Choosing a language model](/docs/getting-started/models/) covers the other backends.

:::caution
GitHub gives workflows that run on pull requests from forks a read-only token and no secrets. On
those pull requests the comment can't be posted and the LLM has no key. The annotations and the
job summary still work.
:::

## Step 7: check each release

A release is a good moment to read all the drift it brings, not only what each pull request
caused. Create `.github/workflows/docs-drift-release.yml`:

```yaml
name: Documentation drift for the release

on:
  release:
    types: [published]

permissions:
  contents: read

jobs:
  drift:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
        with:
          fetch-depth: 0 # the history and the tags
      - uses: glowfin-dev/Glowfin@main
        with:
          changed-since: previous-release
          fail-on-drift: "false"
```

`previous-release` stands for the newest tag before the checked-out commit: on a release, the
release before it. The job summary then holds the drift this release brings. `fail-on-drift:
"false"` keeps the run green, since the release is already out and the report is a list to work
through.

To read the same list before you publish a release, run this on the release commit:

```sh
git fetch --tags
glowfin drift . --no-llm --changed-since previous-release
```

## What you have now

- Every pull request is checked for the drift it causes, with annotations, a comment and a
  failing check on certain drift.
- Every push to the default branch checks all of the documentation.
- Every release gets a report of the drift it brings.

## Next steps

- [Work with drift reports](/docs/guides/drift-reports/): other report formats, fixes, more ways
  to suppress findings, and a scheduled run that opens a pull request with the fixes and keeps a
  tracking issue.
- [Drift report formats](/docs/reference/reports/#github-action-inputs-and-outputs): every input
  and output of the action.
- [Drift detection](/docs/concepts/drift/): what the checks look for, and how they keep false
  alarms down.

## Check locally before each commit

You can also check for documentation drift on your machine before committing changes.
Glowfin provides a pre-commit hook that runs the no-LLM drift check.

### Step 1: add Glowfin to your pre-commit configuration

If your repository already uses [pre-commit](https://pre-commit.com/), add Glowfin
to your `.pre-commit-config.yaml`:

```yaml
repos:
  - repo: https://github.com/glowfin-dev/Glowfin
    rev: v0.3.1
    hooks:
      - id: glowfin-drift
```

If you do not have a `.pre-commit-config.yaml` yet, create one with this content.

### Step 2: install pre-commit

If you have not installed pre-commit, follow its
[installation instructions](https://pre-commit.com/#installation).

From your repository root, run:

```sh
pre-commit install
```

This installs a Git hook that runs the configured checks before each commit.

**Note:** On the first run, pre-commit downloads the Glowfin environment and its dependencies (approximately 800 MB). This may take a minute or more depending on your internet connection. Subsequent runs can reuse the installed environment.

### Step 3: run the check

To run the Glowfin check manually across your repository:

```sh
pre-commit run glowfin-drift --all-files
```

Once installed, pre-commit runs the Glowfin hook automatically before commits.

The hook runs `glowfin drift --no-llm --ci`. It checks eligible documentation
across the repository, not just the files changed in the commit.

If the check finds drift at or above its configured failure threshold, it exits
with a non-zero status and stops the commit. Review the report, fix the
documentation, or dismiss a finding when it is intentionally different from the code.

See [Step 2: clear the existing drift](#step-2-clear-the-existing-drift)
for guidance on fixing or dismissing findings.

## Check the pull request description

Set `check-pr: "true"` under the Glowfin step's `with:` and use `fetch-depth: 0`
on the checkout step. On pull requests, the job summary lists claims about names,
tests or documentation that the committed changes do not support. Unmentioned
files are informational. Description warnings let the job continue.

To run the same check locally, save the description as UTF-8 text and run
`glowfin check-pr origin/main --description-file pr.md` on the PR branch.
Use `--description-file -` to read standard input or `--fail-on-warning`
to exit with status 1 when a claim receives a warning.
